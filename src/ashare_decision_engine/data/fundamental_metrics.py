"""Versioned provider-field dictionaries and strict fundamental coverage gates.

The dictionary is configuration evidence, not an economic fact.  It maps one
accepted provider schema epoch onto the existing ``fundamental_fact_pit.v1``
contract without changing that contract or weakening its atomic-revision
semantics.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from enum import StrEnum
from itertools import pairwise
from typing import Annotated, Any, Final, Literal, Self
from zoneinfo import ZoneInfo

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    ValidationInfo,
    field_serializer,
    field_validator,
    model_validator,
)

from ashare_decision_engine.data.contracts import DatasetName
from ashare_decision_engine.data.fundamentals import (
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    FundamentalStatementIdentity,
    FundamentalUnit,
    PeriodBasis,
    StatementType,
    fundamental_statement_at,
    validate_fundamental_fact_history,
)
from ashare_decision_engine.data.normalizers.common import schema_fingerprint
from ashare_decision_engine.data.quality import (
    QualityIssue,
    QualityReport,
    QualitySeverity,
)

FUNDAMENTAL_METRIC_DICTIONARY_FORMAT_VERSION: Final[Literal["fundamental-metric-dictionary.v1"]] = (
    "fundamental-metric-dictionary.v1"
)
FUNDAMENTAL_SUPPLIED_SCOPE_REPORT_FORMAT_VERSION: Final[
    Literal["fundamental-supplied-scope-completeness-report.v1"]
] = "fundamental-supplied-scope-completeness-report.v1"

_FINGERPRINT_DOMAIN: Final = b"ashare-decision-engine:fundamental-metric-dictionary-body:v1\0"
_SHANGHAI: Final = ZoneInfo("Asia/Shanghai")
_CANONICAL_METRIC: Final = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")

type Sha256 = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_.-]*$")]
type SourceField = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
type ProviderCompanyType = Annotated[
    str,
    Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9][A-Za-z0-9_.:-]*$"),
]
type StatementKey = tuple[
    str,
    StatementType,
    ConsolidationScope,
    FilingType,
    PeriodBasis,
    date,
    date,
]


class _StrictFrozenModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )


class FundamentalSourceProjection(_StrictFrozenModel):
    """One exact provider endpoint/header projection for a company type."""

    statement_type: StatementType
    comp_type: ProviderCompanyType
    source_endpoint: Identifier
    source_schema_version: Annotated[str, Field(min_length=1, max_length=128)]
    source_columns: Annotated[tuple[SourceField, ...], Field(min_length=1)]
    nullable_columns: tuple[SourceField, ...] = ()
    metric_fields: Annotated[tuple[SourceField, ...], Field(min_length=1)]
    source_schema_fingerprint: Sha256

    @field_validator("source_schema_version")
    @classmethod
    def require_canonical_schema_version(cls, value: str) -> str:
        if value != value.strip():
            raise ValueError("source_schema_version must not contain surrounding whitespace")
        return value

    @field_validator("source_columns", "nullable_columns", "metric_fields")
    @classmethod
    def require_canonical_fields(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("source field collections must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_projection_sets(self) -> Self:
        columns = set(self.source_columns)
        if not set(self.nullable_columns) <= columns:
            raise ValueError("nullable_columns must be a subset of source_columns")
        if not set(self.metric_fields) <= columns:
            raise ValueError("metric_fields must be a subset of source_columns")
        return self

    @property
    def key(self) -> tuple[str, str]:
        return self.statement_type.value, self.comp_type


class FundamentalMetricProfile(_StrictFrozenModel):
    """A versioned feature-facing completeness profile for one company type."""

    profile_id: Identifier
    comp_type: ProviderCompanyType
    statement_types: Annotated[tuple[StatementType, ...], Field(min_length=1)]
    filing_types: Annotated[tuple[FilingType, ...], Field(min_length=1)]
    consolidation_scopes: Annotated[
        tuple[ConsolidationScope, ...],
        Field(min_length=1),
    ]

    @field_validator("statement_types", "filing_types", "consolidation_scopes")
    @classmethod
    def require_canonical_enums(cls, value: tuple[Any, ...]) -> tuple[Any, ...]:
        if value != tuple(sorted(set(value), key=lambda item: item.value)):
            raise ValueError("profile enum collections must be sorted and unique")
        return value

    def applies_to(
        self,
        identity: FundamentalStatementIdentity,
        *,
        source_company_type: str,
    ) -> bool:
        """Return whether this profile owns the identity and source company type."""

        canonical = _canonical_identity(identity)
        _require_statement_and_comp_type(
            canonical.statement_type,
            source_company_type,
        )
        return source_company_type == self.comp_type and self.applies_to_identity(canonical)

    def applies_to_identity(self, identity: FundamentalStatementIdentity) -> bool:
        """Return whether non-provider statement dimensions match this profile."""

        canonical = _canonical_identity(identity)
        return (
            canonical.statement_type in self.statement_types
            and canonical.filing_type in self.filing_types
            and canonical.consolidation_scope in self.consolidation_scopes
        )


class FundamentalMetricDefinition(_StrictFrozenModel):
    """Map one provider value field to one canonical raw-statement metric.

    ``canonical_value = source_value * source_scale``.  The scale is explicit,
    Decimal-only, and fingerprinted; no other formula or implicit conversion is
    permitted by this v1 dictionary.
    """

    statement_type: StatementType
    comp_type: ProviderCompanyType
    source_field: SourceField
    metric: Annotated[
        str,
        Field(min_length=1, pattern=r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$"),
    ]
    unit: FundamentalUnit
    currency: Literal["CNY"] | None
    period_basis: PeriodBasis
    source_scale: Annotated[Decimal, Field(gt=Decimal("0"), allow_inf_nan=False)] = Decimal("1")
    required_for_profiles: tuple[Identifier, ...] = ()

    @field_validator("source_scale", mode="before")
    @classmethod
    def require_explicit_scale(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> Decimal:
        if info.mode == "json":
            if type(value) is not str:
                raise ValueError("source_scale must be a canonical decimal JSON string")
            try:
                parsed = Decimal(value)
            except InvalidOperation as error:
                raise ValueError("source_scale must be a canonical decimal JSON string") from error
            if format(parsed, "f") != value:
                raise ValueError("source_scale must be a canonical decimal JSON string")
            value = parsed
        if type(value) is not Decimal or not value.is_finite():
            raise ValueError("source_scale must be an explicit finite Decimal")
        return value

    @field_serializer("source_scale", when_used="json")
    def serialize_source_scale(self, value: Decimal) -> str:
        """Emit one fixed-point representation independent of Decimal notation."""

        return format(value, "f")

    @field_validator("required_for_profiles")
    @classmethod
    def require_canonical_profiles(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("required_for_profiles must be sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_canonical_semantics(self) -> Self:
        expected_basis = (
            PeriodBasis.INSTANT
            if self.statement_type is StatementType.BALANCE_SHEET
            else PeriodBasis.YEAR_TO_DATE
        )
        if self.period_basis is not expected_basis:
            raise ValueError("metric period_basis is incompatible with statement_type")

        currency_unit = self.unit in {
            FundamentalUnit.CURRENCY,
            FundamentalUnit.CURRENCY_PER_SHARE,
        }
        if currency_unit and self.currency != "CNY":
            raise ValueError("currency metrics require currency=CNY")
        if not currency_unit and self.currency is not None:
            raise ValueError("non-currency metrics require currency=None")
        return self

    @property
    def projection_key(self) -> tuple[str, str]:
        return self.statement_type.value, self.comp_type


class FundamentalMetricDictionary(_StrictFrozenModel):
    """One immutable provider schema epoch and its canonical metric semantics."""

    format_version: Literal["fundamental-metric-dictionary.v1"] = (
        FUNDAMENTAL_METRIC_DICTIONARY_FORMAT_VERSION
    )
    dictionary_version: Identifier
    provider: Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]*$")]
    effective_from: date
    effective_to: date | None
    source_projections: Annotated[
        tuple[FundamentalSourceProjection, ...],
        Field(min_length=1),
    ]
    profiles: Annotated[tuple[FundamentalMetricProfile, ...], Field(min_length=1)]
    definitions: Annotated[
        tuple[FundamentalMetricDefinition, ...],
        Field(min_length=1),
    ]
    dictionary_fingerprint: Sha256

    @field_validator("effective_from", "effective_to", mode="before")
    @classmethod
    def require_exact_dates(
        cls,
        value: object,
        info: ValidationInfo,
    ) -> object:
        if info.mode == "json" and value is not None:
            if type(value) is not str:
                raise ValueError("dictionary effective bounds must be canonical date strings")
            try:
                parsed = date.fromisoformat(value)
            except ValueError as error:
                raise ValueError(
                    "dictionary effective bounds must be canonical date strings"
                ) from error
            if parsed.isoformat() != value:
                raise ValueError("dictionary effective bounds must be canonical date strings")
            return parsed
        if value is not None and type(value) is not date:
            raise ValueError("dictionary effective bounds must be exact dates")
        return value

    @field_validator("source_projections")
    @classmethod
    def require_canonical_projection_order(
        cls,
        value: tuple[FundamentalSourceProjection, ...],
    ) -> tuple[FundamentalSourceProjection, ...]:
        keys = tuple(item.key for item in value)
        if keys != tuple(sorted(set(keys))):
            raise ValueError("source_projections must be key-sorted and unique")
        return value

    @field_validator("profiles")
    @classmethod
    def require_canonical_profile_order(
        cls,
        value: tuple[FundamentalMetricProfile, ...],
    ) -> tuple[FundamentalMetricProfile, ...]:
        keys = tuple(item.profile_id for item in value)
        if keys != tuple(sorted(set(keys))):
            raise ValueError("profiles must be profile_id-sorted and unique")
        return value

    @field_validator("definitions")
    @classmethod
    def require_canonical_definition_order(
        cls,
        value: tuple[FundamentalMetricDefinition, ...],
    ) -> tuple[FundamentalMetricDefinition, ...]:
        keys = tuple(_definition_sort_key(item) for item in value)
        if keys != tuple(sorted(keys)):
            raise ValueError("definitions must use canonical order")
        return value

    @model_validator(mode="after")
    def validate_dictionary(self) -> Self:
        if self.effective_to is not None and self.effective_to <= self.effective_from:
            raise ValueError("effective_to must be later than effective_from")

        projections = {item.key: item for item in self.source_projections}
        profile_by_id = {item.profile_id: item for item in self.profiles}
        source_keys: set[tuple[str, str, str]] = set()
        metric_keys: set[tuple[str, str, str]] = set()
        definitions_by_projection: dict[
            tuple[str, str],
            list[FundamentalMetricDefinition],
        ] = defaultdict(list)

        for projection in self.source_projections:
            expected_fingerprint = schema_fingerprint(
                provider=self.provider,
                dataset=DatasetName.FUNDAMENTAL_PIT,
                source_schema_version=projection.source_schema_version,
                columns=projection.source_columns,
            )
            if projection.source_schema_fingerprint != expected_fingerprint:
                raise ValueError("source_schema_fingerprint does not match provider/schema/columns")

        for definition in self.definitions:
            projection_key = definition.projection_key
            if projection_key not in projections:
                raise ValueError("metric definition has no exact source projection")
            source_key = (*projection_key, definition.source_field)
            metric_key = (*projection_key, definition.metric)
            if source_key in source_keys:
                raise ValueError("one source field maps more than once in a projection")
            if metric_key in metric_keys:
                raise ValueError("one canonical metric maps more than once in a projection")
            source_keys.add(source_key)
            metric_keys.add(metric_key)
            definitions_by_projection[projection_key].append(definition)

            for profile_id in definition.required_for_profiles:
                profile = profile_by_id.get(profile_id)
                if profile is None:
                    raise ValueError("metric definition references an unknown profile")
                if (
                    profile.comp_type != definition.comp_type
                    or definition.statement_type not in profile.statement_types
                ):
                    raise ValueError(
                        "metric requirement is outside its profile company/statement scope"
                    )

        for key, projection in projections.items():
            mapped_fields = {
                definition.source_field for definition in definitions_by_projection.get(key, ())
            }
            if mapped_fields != set(projection.metric_fields):
                raise ValueError("projection metric_fields must exactly equal mapped source fields")

        for profile in self.profiles:
            for statement_type in profile.statement_types:
                required = tuple(
                    definition
                    for definition in definitions_by_projection.get(
                        (statement_type.value, profile.comp_type),
                        (),
                    )
                    if profile.profile_id in definition.required_for_profiles
                )
                if not required:
                    raise ValueError("every profile statement_type requires at least one metric")

        expected_fingerprint = _fingerprint_from_parts(
            format_version=self.format_version,
            dictionary_version=self.dictionary_version,
            provider=self.provider,
            effective_from=self.effective_from,
            effective_to=self.effective_to,
            source_projections=self.source_projections,
            profiles=self.profiles,
            definitions=self.definitions,
        )
        if self.dictionary_fingerprint != expected_fingerprint:
            raise ValueError("dictionary_fingerprint does not match canonical body")
        return self

    @classmethod
    def build(
        cls,
        *,
        dictionary_version: str,
        provider: str,
        effective_from: date,
        effective_to: date | None,
        source_projections: tuple[FundamentalSourceProjection, ...],
        profiles: tuple[FundamentalMetricProfile, ...],
        definitions: tuple[FundamentalMetricDefinition, ...],
    ) -> Self:
        """Construct a dictionary while deriving its canonical body fingerprint."""

        fingerprint = _fingerprint_from_parts(
            format_version=FUNDAMENTAL_METRIC_DICTIONARY_FORMAT_VERSION,
            dictionary_version=dictionary_version,
            provider=provider,
            effective_from=effective_from,
            effective_to=effective_to,
            source_projections=source_projections,
            profiles=profiles,
            definitions=definitions,
        )
        return cls(
            format_version=FUNDAMENTAL_METRIC_DICTIONARY_FORMAT_VERSION,
            dictionary_version=dictionary_version,
            provider=provider,
            effective_from=effective_from,
            effective_to=effective_to,
            source_projections=source_projections,
            profiles=profiles,
            definitions=definitions,
            dictionary_fingerprint=fingerprint,
        )

    @property
    def fingerprint(self) -> str:
        """Return the verified semantic-body fingerprint."""

        expected = _fingerprint_from_parts(
            format_version=self.format_version,
            dictionary_version=self.dictionary_version,
            provider=self.provider,
            effective_from=self.effective_from,
            effective_to=self.effective_to,
            source_projections=self.source_projections,
            profiles=self.profiles,
            definitions=self.definitions,
        )
        if self.dictionary_fingerprint != expected:
            raise ValueError("dictionary_fingerprint does not match canonical body")
        return self.dictionary_fingerprint

    def is_effective_on(self, source_publication_date: date) -> bool:
        """Use half-open validity against the source publication's Shanghai date."""

        _require_exact_date(source_publication_date, name="source_publication_date")
        return self.effective_from <= source_publication_date and (
            self.effective_to is None or source_publication_date < self.effective_to
        )

    def projection_for(
        self,
        statement_type: StatementType,
        comp_type: str,
    ) -> FundamentalSourceProjection:
        """Return the sole exact projection for a statement/company-type pair."""

        canonical = _canonical_dictionary(self)
        _require_statement_and_comp_type(statement_type, comp_type)
        matches = tuple(
            item
            for item in canonical.source_projections
            if item.statement_type is statement_type and item.comp_type == comp_type
        )
        if len(matches) != 1:
            raise ValueError("no exact source projection for statement_type/comp_type")
        return matches[0]

    def source_fields_for(
        self,
        statement_type: StatementType,
        comp_type: str,
    ) -> tuple[str, ...]:
        """Return the exact provider value fields, excluding control columns."""

        return self.projection_for(statement_type, comp_type).metric_fields

    def definitions_for_statement(
        self,
        statement_type: StatementType,
        comp_type: str,
    ) -> tuple[FundamentalMetricDefinition, ...]:
        """Return stable definitions for one exact provider projection."""

        canonical = _canonical_dictionary(self)
        _require_statement_and_comp_type(statement_type, comp_type)
        _ = canonical.projection_for(statement_type, comp_type)
        return tuple(
            item
            for item in canonical.definitions
            if item.statement_type is statement_type and item.comp_type == comp_type
        )

    def required_metrics(
        self,
        profile_id: str,
        identity: FundamentalStatementIdentity,
        *,
        source_company_type: str,
    ) -> tuple[str, ...]:
        """Resolve a non-empty required metric set for an applicable identity."""

        canonical = _canonical_dictionary(self)
        canonical_identity = _canonical_identity(identity)
        profile = canonical.profile_for(profile_id)
        if not profile.applies_to(
            canonical_identity,
            source_company_type=source_company_type,
        ):
            raise ValueError("PROFILE_NOT_APPLICABLE")
        required = tuple(
            sorted(
                definition.metric
                for definition in canonical.definitions_for_statement(
                    canonical_identity.statement_type,
                    profile.comp_type,
                )
                if profile.profile_id in definition.required_for_profiles
            )
        )
        if not required:
            raise ValueError("PROFILE_REQUIRED_METRICS_EMPTY")
        return required

    def profile_for(self, profile_id: str) -> FundamentalMetricProfile:
        """Return the sole canonical completeness profile for ``profile_id``."""

        canonical = _canonical_dictionary(self)
        if (
            type(profile_id) is not str
            or re.fullmatch(
                r"[a-z][a-z0-9_.-]*",
                profile_id,
            )
            is None
        ):
            raise ValueError("profile_id must be a canonical versioned identifier")
        matches = tuple(item for item in canonical.profiles if item.profile_id == profile_id)
        if len(matches) != 1:
            raise ValueError("UNKNOWN_METRIC_PROFILE")
        return matches[0]


class FundamentalSuppliedScopeStatus(StrEnum):
    """Whether every identity in the supplied in-memory denominator is complete."""

    COMPLETE_SUPPLIED_SCOPE = "complete_supplied_scope"
    INCOMPLETE_SUPPLIED_SCOPE = "incomplete_supplied_scope"


class FundamentalSuppliedScopeCompletenessReport(_StrictFrozenModel):
    """Assessment of caller-supplied rows, never a provider-history claim."""

    format_version: Literal["fundamental-supplied-scope-completeness-report.v1"] = (
        FUNDAMENTAL_SUPPLIED_SCOPE_REPORT_FORMAT_VERSION
    )
    denominator_kind: Literal["caller_supplied_identities"] = "caller_supplied_identities"
    history_coverage_claim: Literal[False] = False
    source_horizon_verified: Literal[False] = False
    fact_artifact_attested: Literal[False] = False
    profile_id: Identifier
    profile_company_type: ProviderCompanyType
    decision_time: datetime
    dictionary_fingerprints: Annotated[tuple[Sha256, ...], Field(min_length=1)]
    records_fingerprint: Sha256
    expected_scope_fingerprint: Sha256
    expected_identities: Annotated[
        tuple[FundamentalStatementIdentity, ...],
        Field(min_length=1),
    ]
    complete_identities: tuple[FundamentalStatementIdentity, ...]
    missing_identities: tuple[FundamentalStatementIdentity, ...]
    unavailable_identities: tuple[FundamentalStatementIdentity, ...]
    incomplete_identities: tuple[FundamentalStatementIdentity, ...]
    expected_identity_count: Annotated[StrictInt, Field(gt=0)]
    complete_identity_count: Annotated[StrictInt, Field(ge=0)]
    issue_codes: tuple[str, ...]
    status: FundamentalSuppliedScopeStatus

    @field_validator("decision_time")
    @classmethod
    def normalize_decision_time(cls, value: datetime) -> datetime:
        return _aware_utc(value, name="decision_time")

    @field_validator("dictionary_fingerprints", "issue_codes")
    @classmethod
    def require_canonical_strings(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if value != tuple(sorted(set(value))):
            raise ValueError("coverage string collections must be sorted and unique")
        return value

    @field_validator(
        "expected_identities",
        "complete_identities",
        "missing_identities",
        "unavailable_identities",
        "incomplete_identities",
    )
    @classmethod
    def require_canonical_identities(
        cls,
        value: tuple[FundamentalStatementIdentity, ...],
    ) -> tuple[FundamentalStatementIdentity, ...]:
        keys = tuple(_identity_sort_key(item) for item in value)
        if keys != tuple(sorted(set(keys))):
            raise ValueError("coverage identities must be key-sorted and unique")
        return value

    @model_validator(mode="after")
    def validate_derived_coverage(self) -> Self:
        expected = set(self.expected_identities)
        classified_groups = (
            set(self.complete_identities),
            set(self.missing_identities),
            set(self.unavailable_identities),
            set(self.incomplete_identities),
        )
        classified = set().union(*classified_groups)
        if classified != expected:
            raise ValueError("coverage classifications must partition expected identities")
        total_classifications = sum(len(group) for group in classified_groups)
        if total_classifications != len(classified):
            raise ValueError("coverage classifications must be disjoint")
        if self.expected_identity_count != len(self.expected_identities):
            raise ValueError("expected_identity_count does not match expected identities")
        if self.complete_identity_count != len(self.complete_identities):
            raise ValueError("complete_identity_count does not match complete identities")
        if self.expected_scope_fingerprint != _expected_scope_fingerprint(self.expected_identities):
            raise ValueError("expected_scope_fingerprint does not match expected identities")
        accepted = (
            self.complete_identity_count == self.expected_identity_count and not self.issue_codes
        )
        expected_status = (
            FundamentalSuppliedScopeStatus.COMPLETE_SUPPLIED_SCOPE
            if accepted
            else FundamentalSuppliedScopeStatus.INCOMPLETE_SUPPLIED_SCOPE
        )
        if self.status is not expected_status:
            raise ValueError("coverage status does not match exact classifications")
        return self


def canonical_fundamental_metric_dictionary_bytes(
    dictionary: FundamentalMetricDictionary,
) -> bytes:
    """Serialize one defensively revalidated dictionary to canonical JSON bytes."""

    canonical = _canonical_dictionary(dictionary)
    return json.dumps(
        canonical.model_dump(mode="json", exclude_none=False),
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")


def validate_fundamental_metric_dictionary_set(
    dictionaries: Iterable[FundamentalMetricDictionary],
) -> tuple[FundamentalMetricDictionary, ...]:
    """Validate epoch uniqueness, non-overlap, profiles, and metric semantics."""

    if isinstance(dictionaries, (str, bytes)):
        raise ValueError("dictionaries must be an iterable of metric dictionaries")
    try:
        materialized = tuple(_canonical_dictionary(item) for item in dictionaries)
    except TypeError as error:
        raise ValueError("dictionaries must be an iterable of metric dictionaries") from error
    if not materialized:
        raise ValueError("dictionaries must not be empty")

    versions: set[tuple[str, str]] = set()
    fingerprints: set[str] = set()
    by_provider: dict[str, list[FundamentalMetricDictionary]] = defaultdict(list)
    metric_semantics: dict[
        tuple[str, StatementType, str],
        set[tuple[FundamentalUnit, Literal["CNY"] | None, PeriodBasis]],
    ] = defaultdict(set)
    profile_shapes: dict[
        tuple[str, str],
        set[tuple[object, ...]],
    ] = defaultdict(set)
    required_shapes: dict[
        tuple[str, str, StatementType],
        set[tuple[str, ...]],
    ] = defaultdict(set)

    for dictionary in materialized:
        version_key = dictionary.provider, dictionary.dictionary_version
        if version_key in versions:
            raise ValueError("dictionary_version must be unique within a provider")
        if dictionary.fingerprint in fingerprints:
            raise ValueError("dictionary_fingerprint must be unique")
        versions.add(version_key)
        fingerprints.add(dictionary.fingerprint)
        by_provider[dictionary.provider].append(dictionary)

        profile_by_id = {profile.profile_id: profile for profile in dictionary.profiles}
        for profile in dictionary.profiles:
            profile_shapes[(dictionary.provider, profile.profile_id)].add(
                (
                    profile.comp_type,
                    profile.statement_types,
                    profile.filing_types,
                    profile.consolidation_scopes,
                )
            )
            for statement_type in profile.statement_types:
                required_shapes[(dictionary.provider, profile.profile_id, statement_type)].add(
                    tuple(
                        sorted(
                            item.metric
                            for item in dictionary.definitions
                            if item.statement_type is statement_type
                            and item.comp_type == profile.comp_type
                            and profile.profile_id in item.required_for_profiles
                        )
                    )
                )
        for definition in dictionary.definitions:
            metric_semantics[
                (dictionary.provider, definition.statement_type, definition.metric)
            ].add((definition.unit, definition.currency, definition.period_basis))
            for profile_id in definition.required_for_profiles:
                if profile_id not in profile_by_id:  # pragma: no cover - model invariant
                    raise ValueError("definition references an unknown profile")

    for provider, provider_dictionaries in by_provider.items():
        ordered = sorted(provider_dictionaries, key=lambda item: item.effective_from)
        for previous, current in pairwise(ordered):
            if previous.effective_to is None or current.effective_from < previous.effective_to:
                raise ValueError(f"dictionary validity intervals overlap for provider {provider}")

    if any(len(shapes) != 1 for shapes in metric_semantics.values()):
        raise ValueError("canonical metric semantics drift across dictionary versions")
    if any(len(shapes) != 1 for shapes in profile_shapes.values()):
        raise ValueError("profile applicability drifts without a new profile_id")
    if any(len(shapes) != 1 for shapes in required_shapes.values()):
        raise ValueError("required metric set drifts without a new profile_id")

    return tuple(
        sorted(
            materialized,
            key=lambda item: (
                item.provider,
                item.effective_from,
                item.dictionary_version,
                item.fingerprint,
            ),
        )
    )


def fundamental_metric_dictionary_at(
    dictionaries: Iterable[FundamentalMetricDictionary],
    *,
    provider: str,
    source_publication_date: date,
) -> FundamentalMetricDictionary:
    """Select the sole dictionary epoch active at a publication date."""

    canonical = validate_fundamental_metric_dictionary_set(dictionaries)
    if type(provider) is not str or re.fullmatch(r"[a-z][a-z0-9_]*", provider) is None:
        raise ValueError("provider must be a canonical provider identifier")
    _require_exact_date(source_publication_date, name="source_publication_date")
    return _dictionary_at_canonical(
        canonical,
        provider=provider,
        source_publication_date=source_publication_date,
    )


def validate_fundamental_revision_completeness(
    records: Iterable[FundamentalFactRecord],
    *,
    dictionaries: Iterable[FundamentalMetricDictionary],
    profile_id: str,
) -> QualityReport:
    """Validate every applicable revision bundle against one metric profile."""

    materialized = tuple(records)
    canonical_dictionaries = validate_fundamental_metric_dictionary_set(dictionaries)
    base_report = validate_fundamental_fact_history(materialized)
    if base_report.has_errors:
        return base_report
    canonical_records = tuple(_canonical_fact(record) for record in materialized)
    return _revision_completeness_report(
        canonical_records,
        dictionaries=canonical_dictionaries,
        profile_id=profile_id,
    )


def fundamental_statement_at_profile(
    records: Iterable[FundamentalFactRecord],
    decision_time: datetime,
    *,
    identity: FundamentalStatementIdentity,
    dictionaries: Iterable[FundamentalMetricDictionary],
    profile_id: str,
) -> tuple[FundamentalFactRecord, ...]:
    """Resolve an atomic revision only after all applicable bundles are complete."""

    materialized = tuple(records)
    canonical_dictionaries = validate_fundamental_metric_dictionary_set(dictionaries)
    canonical_identity = _canonical_identity(identity)
    scoped_records = tuple(
        record
        for record in materialized
        if type(record) is FundamentalFactRecord
        and record.statement_identity.key == canonical_identity.key
    )
    completeness = validate_fundamental_revision_completeness(
        scoped_records,
        dictionaries=canonical_dictionaries,
        profile_id=profile_id,
    )
    completeness.raise_for_errors()
    raw_selected = fundamental_statement_at(
        materialized,
        decision_time,
        identity=canonical_identity,
    )
    first = raw_selected[0]
    dictionary = fundamental_metric_dictionary_at(
        canonical_dictionaries,
        provider=first.pit.provider,
        source_publication_date=_publication_date(first.published_at),
    )
    required = dictionary.required_metrics(
        profile_id,
        canonical_identity,
        source_company_type=first.source_company_type,
    )
    return fundamental_statement_at(
        materialized,
        decision_time,
        identity=canonical_identity,
        expected_metrics=required,
    )


def assess_fundamental_supplied_scope_completeness(
    records: Iterable[FundamentalFactRecord],
    decision_time: datetime,
    *,
    expected_identities: Iterable[FundamentalStatementIdentity],
    dictionaries: Iterable[FundamentalMetricDictionary],
    profile_id: str,
) -> FundamentalSuppliedScopeCompletenessReport:
    """Assess exact as-of completeness of a caller-supplied in-memory slice.

    This pure API has no manifest-attested fact artifact, acquisition horizon,
    or full-market denominator.  Its result deliberately cannot assert
    provider-history or market coverage.
    """

    normalized_decision_time = _aware_utc(decision_time, name="decision_time")
    canonical_dictionaries = validate_fundamental_metric_dictionary_set(dictionaries)
    expected = _canonical_expected_identities(expected_identities)
    materialized = tuple(records)
    base_report = validate_fundamental_fact_history(materialized)
    fingerprints = tuple(sorted(item.fingerprint for item in canonical_dictionaries))
    profile_company_type = _profile_company_type(
        canonical_dictionaries,
        profile_id=profile_id,
    )
    records_fingerprint = _records_fingerprint(materialized)
    expected_scope_fingerprint = _expected_scope_fingerprint(expected)

    if base_report.has_errors:
        if not materialized and {item.code for item in base_report.issues} == {"EMPTY_DATASET"}:
            early_missing = expected
            early_incomplete: tuple[FundamentalStatementIdentity, ...] = ()
        else:
            early_missing = ()
            early_incomplete = expected
        return _coverage_report(
            profile_id=profile_id,
            profile_company_type=profile_company_type,
            decision_time=normalized_decision_time,
            dictionary_fingerprints=fingerprints,
            records_fingerprint=records_fingerprint,
            expected_scope_fingerprint=expected_scope_fingerprint,
            expected=expected,
            complete=(),
            missing=early_missing,
            unavailable=(),
            incomplete=early_incomplete,
            issue_codes=tuple(sorted({item.code for item in base_report.issues})),
        )

    canonical_records = tuple(_canonical_fact(record) for record in materialized)
    expected_keys = {identity.key for identity in expected}
    scoped_records = tuple(
        record for record in canonical_records if record.statement_identity.key in expected_keys
    )
    completeness = (
        _revision_completeness_report(
            scoped_records,
            dictionaries=canonical_dictionaries,
            profile_id=profile_id,
        )
        if scoped_records
        else QualityReport(dataset=DatasetName.FUNDAMENTAL_PIT, row_count=0)
    )
    invalid_identity_keys = {
        issue.record_key[:7]
        for issue in completeness.issues
        if issue.severity is QualitySeverity.ERROR and len(issue.record_key) >= 7
    }

    records_by_identity: dict[StatementKey, list[FundamentalFactRecord]] = defaultdict(list)
    for record in canonical_records:
        records_by_identity[record.statement_identity.key].append(record)

    complete: list[FundamentalStatementIdentity] = []
    missing: list[FundamentalStatementIdentity] = []
    unavailable: list[FundamentalStatementIdentity] = []
    incomplete: list[FundamentalStatementIdentity] = []
    extra_issue_codes: set[str] = set()

    for identity in expected:
        identity_records = tuple(records_by_identity.get(identity.key, ()))
        if not identity_records:
            missing.append(identity)
            extra_issue_codes.add("EXPECTED_STATEMENT_IDENTITY_MISSING")
            continue
        if _identity_record_key(identity) in invalid_identity_keys:
            incomplete.append(identity)
            continue

        eligible = tuple(
            record
            for record in identity_records
            if record.published_at <= normalized_decision_time
            and record.pit.available_at is not None
            and record.pit.available_at <= normalized_decision_time
        )
        if not eligible:
            unavailable.append(identity)
            extra_issue_codes.add("NO_AVAILABLE_STATEMENT_REVISION")
            continue
        selected_sequence = max(record.revision_sequence for record in eligible)
        selected = tuple(
            record for record in eligible if record.revision_sequence == selected_sequence
        )
        if not _selected_bundle_is_profile_complete(
            selected,
            identity=identity,
            dictionaries=canonical_dictionaries,
            profile_id=profile_id,
        ):
            incomplete.append(identity)
            extra_issue_codes.add("SELECTED_REVISION_PROFILE_INCOMPLETE")
            continue
        complete.append(identity)

    issue_codes = tuple(sorted({item.code for item in completeness.issues} | extra_issue_codes))
    return _coverage_report(
        profile_id=profile_id,
        profile_company_type=profile_company_type,
        decision_time=normalized_decision_time,
        dictionary_fingerprints=fingerprints,
        records_fingerprint=records_fingerprint,
        expected_scope_fingerprint=expected_scope_fingerprint,
        expected=expected,
        complete=tuple(complete),
        missing=tuple(missing),
        unavailable=tuple(unavailable),
        incomplete=tuple(incomplete),
        issue_codes=issue_codes,
    )


def _revision_completeness_report(
    records: tuple[FundamentalFactRecord, ...],
    *,
    dictionaries: tuple[FundamentalMetricDictionary, ...],
    profile_id: str,
) -> QualityReport:
    issues: list[QualityIssue] = []
    bundles: dict[
        tuple[StatementKey, str],
        list[FundamentalFactRecord],
    ] = defaultdict(list)
    for record in records:
        bundles[(record.statement_identity.key, record.revision_id)].append(record)

    applicable_bundle_count = 0
    for key in sorted(bundles, key=_bundle_sort_key):
        bundle = tuple(bundles[key])
        first = bundle[0]
        identity = first.statement_identity
        try:
            dictionary = _dictionary_at_canonical(
                dictionaries,
                provider=first.pit.provider,
                source_publication_date=_publication_date(first.published_at),
            )
            profile = dictionary.profile_for(profile_id)
        except ValueError as error:
            issues.append(
                _issue(
                    "METRIC_DICTIONARY_UNAVAILABLE",
                    str(error),
                    *_identity_record_key(identity),
                    first.revision_id,
                )
            )
            continue
        if profile.applies_to_identity(identity) and profile.comp_type != first.source_company_type:
            issues.append(
                _issue(
                    "PROFILE_COMP_TYPE_MISMATCH",
                    "revision source company type differs from the metric profile",
                    *_identity_record_key(identity),
                    first.revision_id,
                    first.source_company_type,
                    profile.comp_type,
                )
            )
            continue
        if not profile.applies_to(
            identity,
            source_company_type=first.source_company_type,
        ):
            continue
        applicable_bundle_count += 1
        issues.extend(
            _bundle_issues(
                bundle,
                dictionary=dictionary,
                profile=profile,
            )
        )

    if records and applicable_bundle_count == 0:
        issues.append(
            _issue(
                "PROFILE_SCOPE_EMPTY",
                "no supplied revision bundle is applicable to the metric profile",
                profile_id,
            )
        )
    return QualityReport(
        dataset=DatasetName.FUNDAMENTAL_PIT,
        row_count=len(records),
        issues=tuple(sorted(issues, key=_issue_sort_key)),
    )


def _bundle_issues(
    bundle: tuple[FundamentalFactRecord, ...],
    *,
    dictionary: FundamentalMetricDictionary,
    profile: FundamentalMetricProfile,
) -> tuple[QualityIssue, ...]:
    first = bundle[0]
    identity = first.statement_identity
    record_key = (*_identity_record_key(identity), first.revision_id)
    definitions = tuple(
        item
        for item in dictionary.definitions
        if item.statement_type is identity.statement_type and item.comp_type == profile.comp_type
    )
    by_metric = {item.metric: item for item in definitions}
    actual = {record.metric for record in bundle}
    required = {
        definition.metric
        for definition in definitions
        if profile.profile_id in definition.required_for_profiles
    }
    issues: list[QualityIssue] = []

    for metric in sorted(actual - set(by_metric)):
        issues.append(
            _issue(
                "METRIC_NOT_IN_DICTIONARY",
                "revision contains a canonical metric absent from the active dictionary",
                *record_key,
                metric,
            )
        )
    for metric in sorted(required - actual):
        issues.append(
            _issue(
                "PROFILE_REQUIRED_METRIC_MISSING",
                "revision is missing a metric required by the selected profile",
                *record_key,
                metric,
            )
        )
    for record in sorted(bundle, key=lambda item: item.metric):
        definition = by_metric.get(record.metric)
        if definition is None:
            continue
        if (
            record.unit is not definition.unit
            or record.currency != definition.currency
            or record.period_basis is not definition.period_basis
        ):
            issues.append(
                _issue(
                    "METRIC_DICTIONARY_SEMANTICS_MISMATCH",
                    "fact unit/currency/period basis differs from its dictionary definition",
                    *record_key,
                    record.metric,
                )
            )
    return tuple(issues)


def _selected_bundle_is_profile_complete(
    selected: tuple[FundamentalFactRecord, ...],
    *,
    identity: FundamentalStatementIdentity,
    dictionaries: tuple[FundamentalMetricDictionary, ...],
    profile_id: str,
) -> bool:
    if not selected:
        return False
    first = selected[0]
    try:
        dictionary = _dictionary_at_canonical(
            dictionaries,
            provider=first.pit.provider,
            source_publication_date=_publication_date(first.published_at),
        )
        profile = dictionary.profile_for(profile_id)
        if not profile.applies_to(
            identity,
            source_company_type=first.source_company_type,
        ):
            return False
        return not _bundle_issues(
            selected,
            dictionary=dictionary,
            profile=profile,
        )
    except ValueError:
        return False


def _dictionary_at_canonical(
    dictionaries: tuple[FundamentalMetricDictionary, ...],
    *,
    provider: str,
    source_publication_date: date,
) -> FundamentalMetricDictionary:
    """Select from an already revalidated dictionary set without quadratic replay."""

    matches = tuple(
        item
        for item in dictionaries
        if item.provider == provider
        and item.effective_from <= source_publication_date
        and (item.effective_to is None or source_publication_date < item.effective_to)
    )
    if len(matches) != 1:
        raise ValueError("no unique metric dictionary for provider/publication date")
    return matches[0]


def _coverage_report(
    *,
    profile_id: str,
    profile_company_type: str,
    decision_time: datetime,
    dictionary_fingerprints: tuple[str, ...],
    records_fingerprint: str,
    expected_scope_fingerprint: str,
    expected: tuple[FundamentalStatementIdentity, ...],
    complete: tuple[FundamentalStatementIdentity, ...],
    missing: tuple[FundamentalStatementIdentity, ...],
    unavailable: tuple[FundamentalStatementIdentity, ...],
    incomplete: tuple[FundamentalStatementIdentity, ...],
    issue_codes: tuple[str, ...],
) -> FundamentalSuppliedScopeCompletenessReport:
    status = (
        FundamentalSuppliedScopeStatus.COMPLETE_SUPPLIED_SCOPE
        if len(complete) == len(expected) and not issue_codes
        else FundamentalSuppliedScopeStatus.INCOMPLETE_SUPPLIED_SCOPE
    )
    return FundamentalSuppliedScopeCompletenessReport(
        format_version=FUNDAMENTAL_SUPPLIED_SCOPE_REPORT_FORMAT_VERSION,
        denominator_kind="caller_supplied_identities",
        history_coverage_claim=False,
        source_horizon_verified=False,
        fact_artifact_attested=False,
        profile_id=profile_id,
        profile_company_type=profile_company_type,
        decision_time=decision_time,
        dictionary_fingerprints=dictionary_fingerprints,
        records_fingerprint=records_fingerprint,
        expected_scope_fingerprint=expected_scope_fingerprint,
        expected_identities=expected,
        complete_identities=tuple(sorted(complete, key=_identity_sort_key)),
        missing_identities=tuple(sorted(missing, key=_identity_sort_key)),
        unavailable_identities=tuple(sorted(unavailable, key=_identity_sort_key)),
        incomplete_identities=tuple(sorted(incomplete, key=_identity_sort_key)),
        expected_identity_count=len(expected),
        complete_identity_count=len(complete),
        issue_codes=tuple(sorted(set(issue_codes))),
        status=status,
    )


def _canonical_expected_identities(
    identities: Iterable[FundamentalStatementIdentity],
) -> tuple[FundamentalStatementIdentity, ...]:
    if isinstance(identities, (str, bytes)):
        raise ValueError("expected_identities must be an iterable of identities")
    try:
        materialized = tuple(_canonical_identity(item) for item in identities)
    except TypeError as error:
        raise ValueError("expected_identities must be an iterable of identities") from error
    if not materialized:
        raise ValueError("expected_identities must not be empty")
    keys = tuple(_identity_sort_key(item) for item in materialized)
    if keys != tuple(sorted(set(keys))):
        raise ValueError("expected_identities must be key-sorted and unique")
    return materialized


def _profile_company_type(
    dictionaries: tuple[FundamentalMetricDictionary, ...],
    *,
    profile_id: str,
) -> str:
    if (
        type(profile_id) is not str
        or re.fullmatch(
            r"[a-z][a-z0-9_.-]*",
            profile_id,
        )
        is None
    ):
        raise ValueError("profile_id must be a canonical versioned identifier")
    profiles = [
        profile
        for dictionary in dictionaries
        for profile in dictionary.profiles
        if profile.profile_id == profile_id
    ]
    company_types = {profile.comp_type for profile in profiles}
    if not company_types:
        raise ValueError("UNKNOWN_METRIC_PROFILE")
    if len(company_types) != 1:
        raise ValueError("AMBIGUOUS_PROFILE_COMP_TYPE")
    return next(iter(company_types))


def _records_fingerprint(records: tuple[FundamentalFactRecord, ...]) -> str:
    rows = sorted(
        json.dumps(
            _canonical_fact(record).model_dump(mode="json", exclude_none=False),
            allow_nan=False,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
        for record in records
    )
    return _domain_hash(
        b"ashare-decision-engine:fundamental-supplied-records:v1\0",
        b"[" + b",".join(rows) + b"]",
    )


def _expected_scope_fingerprint(
    identities: tuple[FundamentalStatementIdentity, ...],
) -> str:
    rows = tuple(
        json.dumps(
            _canonical_identity(identity).model_dump(mode="json", exclude_none=False),
            allow_nan=False,
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("ascii")
        for identity in identities
    )
    return _domain_hash(
        b"ashare-decision-engine:fundamental-supplied-scope:v1\0",
        b"[" + b",".join(rows) + b"]",
    )


def _domain_hash(domain: bytes, payload: bytes) -> str:
    digest = hashlib.sha256()
    digest.update(domain)
    digest.update(payload)
    return digest.hexdigest()


def _canonical_dictionary(
    dictionary: FundamentalMetricDictionary,
) -> FundamentalMetricDictionary:
    if type(dictionary) is not FundamentalMetricDictionary:
        raise ValueError("dictionary must be an exact FundamentalMetricDictionary")
    return FundamentalMetricDictionary.model_validate(
        dictionary.model_dump(mode="python", warnings=False)
    )


def _canonical_identity(
    identity: FundamentalStatementIdentity,
) -> FundamentalStatementIdentity:
    if type(identity) is not FundamentalStatementIdentity:
        raise ValueError("identity must be an exact FundamentalStatementIdentity")
    return FundamentalStatementIdentity.model_validate(
        identity.model_dump(mode="python", warnings=False)
    )


def _canonical_fact(record: FundamentalFactRecord) -> FundamentalFactRecord:
    if type(record) is not FundamentalFactRecord:
        raise ValueError("record must be an exact FundamentalFactRecord")
    return FundamentalFactRecord.model_validate(record.model_dump(mode="python", warnings=False))


def _fingerprint_from_parts(
    *,
    format_version: str,
    dictionary_version: str,
    provider: str,
    effective_from: date,
    effective_to: date | None,
    source_projections: tuple[FundamentalSourceProjection, ...],
    profiles: tuple[FundamentalMetricProfile, ...],
    definitions: tuple[FundamentalMetricDefinition, ...],
) -> str:
    body = {
        "definitions": [item.model_dump(mode="json") for item in definitions],
        "dictionary_version": dictionary_version,
        "effective_from": effective_from.isoformat(),
        "effective_to": effective_to.isoformat() if effective_to is not None else None,
        "format_version": format_version,
        "profiles": [item.model_dump(mode="json") for item in profiles],
        "provider": provider,
        "source_projections": [item.model_dump(mode="json") for item in source_projections],
    }
    payload = json.dumps(
        body,
        allow_nan=False,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    digest = hashlib.sha256()
    digest.update(_FINGERPRINT_DOMAIN)
    digest.update(payload)
    return digest.hexdigest()


def _definition_sort_key(
    definition: FundamentalMetricDefinition,
) -> tuple[str, str, str, str]:
    return (
        definition.statement_type.value,
        definition.comp_type,
        definition.source_field,
        definition.metric,
    )


def _identity_sort_key(identity: FundamentalStatementIdentity) -> tuple[str, ...]:
    return _identity_record_key(identity)


def _identity_record_key(identity: FundamentalStatementIdentity) -> tuple[str, ...]:
    return (
        identity.symbol,
        identity.statement_type.value,
        identity.consolidation_scope.value,
        identity.filing_type.value,
        identity.period_basis.value,
        identity.period_start.isoformat(),
        identity.period_end.isoformat(),
    )


def _bundle_sort_key(key: tuple[StatementKey, str]) -> tuple[str, ...]:
    identity_key, revision_id = key
    (
        symbol,
        statement_type,
        consolidation_scope,
        filing_type,
        period_basis,
        period_start,
        period_end,
    ) = identity_key
    return (
        symbol,
        statement_type.value,
        consolidation_scope.value,
        filing_type.value,
        period_basis.value,
        period_start.isoformat(),
        period_end.isoformat(),
        revision_id,
    )


def _publication_date(value: datetime) -> date:
    return value.astimezone(_SHANGHAI).date()


def _aware_utc(value: datetime, *, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value.astimezone(UTC)


def _require_exact_date(value: date, *, name: str) -> None:
    if type(value) is not date:
        raise ValueError(f"{name} must be an exact date")


def _require_statement_and_comp_type(
    statement_type: StatementType,
    comp_type: str,
) -> None:
    if type(statement_type) is not StatementType:
        raise ValueError("statement_type must be an exact StatementType")
    if (
        type(comp_type) is not str
        or re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9_.:-]*",
            comp_type,
        )
        is None
    ):
        raise ValueError("comp_type must be a canonical provider company type")


def _issue(code: str, message: str, *record_key: str) -> QualityIssue:
    return QualityIssue(
        code=code,
        severity=QualitySeverity.ERROR,
        message=message,
        record_key=record_key,
    )


def _issue_sort_key(issue: QualityIssue) -> tuple[str, tuple[str, ...], str]:
    return issue.code, issue.record_key, issue.message


__all__ = [
    "FUNDAMENTAL_METRIC_DICTIONARY_FORMAT_VERSION",
    "FUNDAMENTAL_SUPPLIED_SCOPE_REPORT_FORMAT_VERSION",
    "FundamentalMetricDefinition",
    "FundamentalMetricDictionary",
    "FundamentalMetricProfile",
    "FundamentalSourceProjection",
    "FundamentalSuppliedScopeCompletenessReport",
    "FundamentalSuppliedScopeStatus",
    "assess_fundamental_supplied_scope_completeness",
    "canonical_fundamental_metric_dictionary_bytes",
    "fundamental_metric_dictionary_at",
    "fundamental_statement_at_profile",
    "validate_fundamental_metric_dictionary_set",
    "validate_fundamental_revision_completeness",
]
