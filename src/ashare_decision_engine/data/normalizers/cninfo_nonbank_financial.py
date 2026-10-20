"""Current-column facts from the separately reviewed nonbank source epoch."""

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
from ashare_decision_engine.data.providers.cninfo_financial import SHANGHAI
from ashare_decision_engine.data.providers.cninfo_nonbank_financial import source_result

PROFILE = "cninfo-nonbank-original-statements.v1"
NORMALIZER = "cninfo.original-nonbank-statements.observed.v1"
DICTIONARY_FILE = "fundamental_metric_dictionary.cninfo_nonbank.v1.json"
DICTIONARY_SHA256 = "430b1e30eb04adc61dc39c6dd55412c7f8513d484b920f07e4f19efb13e3cfd9"


def normalize_original_statements(
    payload: dict[str, Any], dictionary: FundamentalMetricDictionary, *, normalized_at: datetime,
) -> tuple[FundamentalFactRecord, ...]:
    if hashlib.sha256(canonical_fundamental_metric_dictionary_bytes(dictionary)).hexdigest() != DICTIONARY_SHA256:
        raise ValueError("nonbank dictionary differs from the reviewed epoch")
    result = source_result(payload)
    if normalized_at.utcoffset() is None or not result.observed_at <= normalized_at <= datetime.now(UTC):
        raise ValueError("nonbank normalization clock precedes observation or is future/naive")
    normalized_at = normalized_at.astimezone(UTC)
    records = []
    for row in result.rows:
        end, publication = date.fromisoformat(row["period_end"]), date.fromisoformat(row["publication_date"])
        if publication < dictionary.effective_from or (dictionary.effective_to is not None and publication >= dictionary.effective_to):
            raise ValueError("nonbank dictionary does not cover publication date")
        published = datetime.combine(publication, time.max, SHANGHAI).astimezone(UTC)
        revision = f"cninfo-original-{row['document_id']}-{row['document_sha256']}"
        for definition in dictionary.definitions:
            instant = definition.statement_type is StatementType.BALANCE_SHEET
            records.append(FundamentalFactRecord(
                symbol=row["symbol"], statement_type=definition.statement_type,
                consolidation_scope=ConsolidationScope.CONSOLIDATED,
                filing_type=FilingType.FY if end.month == 12 else FilingType.H1,
                period_basis=PeriodBasis.INSTANT if instant else PeriodBasis.YEAR_TO_DATE,
                period_start=end if instant else date(end.year, 1, 1), period_end=end,
                metric=definition.metric, value=Decimal(row[definition.source_field]) * definition.source_scale,
                unit=definition.unit, currency=definition.currency, source_company_type="nonbank",
                revision_id=revision, revision_sequence=0, revision_status=RevisionStatus.ORIGINAL,
                published_at=published, publication_time_basis=PublicationTimeBasis.SOURCE_DATE_END_OF_DAY,
                source_document_reference=f"{row['source_url']}#sha256={row['document_sha256']}",
                evidence_kind=FUNDAMENTAL_FACT_EVIDENCE_KIND,
                pit=PITMetadata(event_time=datetime.combine(end, time(), SHANGHAI),
                    available_at=result.observed_at, observed_at=result.observed_at, ingested_at=normalized_at,
                    provider="cninfo", source_record_id=f"{row['document_id']}:{definition.source_field}",
                    source_updated_at=None, revision_id=revision, ingestion_run_id=result.request_id),
            ))
    facts = tuple(records)
    validate_fundamental_revision_completeness(facts, dictionaries=(dictionary,), profile_id=PROFILE).raise_for_errors()
    return facts
