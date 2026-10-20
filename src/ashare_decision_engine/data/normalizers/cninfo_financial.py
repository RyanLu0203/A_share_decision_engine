"""Original bank income facts from the separately pinned CNINFO source epoch.

The complete three-metric projection is atomic per original statement. It does
not certify correction-population coverage or any balance/cash-flow statement.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, date, datetime, time
from decimal import Decimal
from typing import Any

from ashare_decision_engine.data.contracts import PITMetadata
from ashare_decision_engine.data.fundamental_metrics import (
    FundamentalMetricDictionary,
    canonical_fundamental_metric_dictionary_bytes,
    validate_fundamental_revision_completeness,
)
from ashare_decision_engine.data.fundamentals import (
    FUNDAMENTAL_FACT_EVIDENCE_KIND,
    ConsolidationScope,
    FilingType,
    FundamentalFactRecord,
    PeriodBasis,
    PublicationTimeBasis,
    RevisionStatus,
    StatementType,
)
from ashare_decision_engine.data.providers.cninfo_financial import SHANGHAI, source_result

PROFILE = "cninfo-bank-consolidated-income.v1"
NORMALIZER = "cninfo.original-bank-income.observed.v1"
DICTIONARY_FILE = "fundamental_metric_dictionary.cninfo_bank_income.v1.json"
DICTIONARY_SHA256 = "12595e0a4ae4377f76ca3655e13a3dce74496ceef5bb78a24bad0ab95055a8e9"


def normalize_original_income(
    payload: dict[str, Any],
    dictionary: FundamentalMetricDictionary,
    *,
    normalized_at: datetime,
) -> tuple[FundamentalFactRecord, ...]:
    """Replay native evidence and expand two wide statements into six facts.

    Actual acquisition is the conservative availability bound. The later
    normalization clock is separately retained as ingested_at. A past filing
    date never makes these facts usable by this system before acquisition.
    """
    if hashlib.sha256(canonical_fundamental_metric_dictionary_bytes(dictionary)).hexdigest() != DICTIONARY_SHA256:
        raise ValueError("CNINFO income dictionary differs from the reviewed epoch")
    result = source_result(payload)
    if normalized_at.tzinfo is None or normalized_at.utcoffset() is None:
        raise ValueError("financial normalization clock must be timezone-aware")
    normalized_at = normalized_at.astimezone(UTC)
    if not result.observed_at <= normalized_at <= datetime.now(UTC):
        raise ValueError("financial normalization clock precedes observation or is future")
    records = []
    for row in result.rows:
        end = date.fromisoformat(row["period_end"])
        publication = date.fromisoformat(row["publication_date"])
        if not dictionary.effective_from <= publication or (
            dictionary.effective_to is not None and publication >= dictionary.effective_to
        ):
            raise ValueError("income dictionary does not cover the source publication")
        published_at = datetime.combine(publication, time.max, SHANGHAI).astimezone(UTC)
        revision_id = f"cninfo-original-{row['document_id']}-{row['document_sha256']}"
        for definition in dictionary.definitions:
            records.append(FundamentalFactRecord(
                symbol=row["symbol"], statement_type=StatementType.INCOME_STATEMENT,
                consolidation_scope=ConsolidationScope.CONSOLIDATED,
                filing_type=FilingType.FY if end.month == 12 else FilingType.H1,
                period_basis=PeriodBasis.YEAR_TO_DATE, period_start=date(end.year, 1, 1), period_end=end,
                metric=definition.metric, value=Decimal(row[definition.source_field]) * definition.source_scale,
                unit=definition.unit, currency=definition.currency, source_company_type="bank",
                revision_id=revision_id, revision_sequence=0, revision_status=RevisionStatus.ORIGINAL,
                published_at=published_at, publication_time_basis=PublicationTimeBasis.SOURCE_DATE_END_OF_DAY,
                source_document_reference=f"{row['source_url']}#sha256={row['document_sha256']}",
                evidence_kind=FUNDAMENTAL_FACT_EVIDENCE_KIND,
                pit=PITMetadata(event_time=datetime.combine(end, time(), SHANGHAI),
                    available_at=result.observed_at, observed_at=result.observed_at, ingested_at=normalized_at,
                    provider="cninfo", source_record_id=f"{row['document_id']}:{definition.source_field}",
                    source_updated_at=None, revision_id=revision_id, ingestion_run_id=result.request_id),
            ))
    canonical = tuple(records)
    validate_fundamental_revision_completeness(canonical, dictionaries=(dictionary,), profile_id=PROFILE).raise_for_errors()
    return canonical
