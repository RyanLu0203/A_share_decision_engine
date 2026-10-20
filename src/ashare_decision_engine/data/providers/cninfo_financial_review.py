"""Bounded observed review input for the pinned original-income source epoch.

Manual semantic judgments are evidence declarations, not source authority. This
profile verifies their closure and preserves unresolved revision coverage.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from pathlib import PurePosixPath, PureWindowsPath
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from ashare_decision_engine.data.providers import cninfo_financial as income
from ashare_decision_engine.data.providers.cninfo import (
    _issuer,
    _query_rows,
    document_url,
    query_request,
)

PROFILE: Final = "cninfo.original-income-observed-review.v1"
TARGETS = tuple(sorted(income.FILINGS))
RelationKind = Literal[
    "original_selected_statement", "selected_companion", "selected_corroboration",
    "pre_original_publication", "reviewed_body_without_target_revision",
    "unresolved", "declared_replacement",
]


class ReviewModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


def observed_utc(value: datetime) -> datetime:
    if value.utcoffset() != timedelta(0) or value > datetime.now(UTC):
        raise ValueError("review clock must be observed UTC")
    return value


class ReviewArtifact(ReviewModel):
    path: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("path")
    @classmethod
    def safe_path(cls, value: str) -> str:
        path = PurePosixPath(value)
        if (not value or path.is_absolute() or PureWindowsPath(value).drive
            or "\\" in value or "\x00" in value or path.as_posix() != value or ".." in path.parts):
            raise ValueError("review artifact must use a safe relative path")
        if path.suffix not in {".pdf", ".json", ".png"}:
            raise ValueError("review artifact must be PDF, JSON or PNG")
        return value


class ReviewQuery(ReviewModel):
    start: date
    end: date
    capture_started_at: datetime
    capture_completed_at: datetime
    request: dict[str, Any]
    response: dict[str, Any]

    _started = field_validator("capture_started_at")(observed_utc)
    _completed = field_validator("capture_completed_at")(observed_utc)

    @model_validator(mode="after")
    def clocks(self) -> ReviewQuery:
        if self.start > self.end or self.capture_started_at > self.capture_completed_at:
            raise ValueError("review query dates or clocks are reversed")
        if self.end > self.capture_completed_at.astimezone(income.SHANGHAI).date():
            raise ValueError("review query includes an unobserved future publication day")
        return self


class ReviewRelation(ReviewModel):
    target_document_id: str
    kind: RelationKind
    rationale: str = Field(min_length=1, max_length=4000)

    @field_validator("rationale")
    @classmethod
    def nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("review relation needs source-bound rationale")
        return value


class ReviewedDocument(ReviewModel):
    document_id: str
    pdf: ReviewArtifact
    body_observed_at: datetime
    review_scope: Literal["complete_body", "selected_statement_pages", "unreviewed"]
    evidence: tuple[ReviewArtifact, ...] = Field(min_length=1, max_length=8)
    relations: tuple[ReviewRelation, ...]

    _observed = field_validator("body_observed_at")(observed_utc)

    @model_validator(mode="after")
    def relation_cohort(self) -> ReviewedDocument:
        if not self.pdf.path.endswith(".pdf"):
            raise ValueError("reviewed document requires a PDF")
        if tuple(r.target_document_id for r in self.relations) != TARGETS:
            raise ValueError("document relations must cover both original targets in order")
        if self.review_scope == "unreviewed" and any(r.kind != "unresolved" for r in self.relations):
            raise ValueError("unreviewed body cannot declare a resolved semantic relation")
        if self.review_scope != "complete_body" and any(
            r.kind == "reviewed_body_without_target_revision" for r in self.relations
        ):
            raise ValueError("selected pages cannot assert a full-body negative judgment")
        return self


class FinancialSourceReview(ReviewModel):
    format: Literal["cninfo.original-income-observed-review.v1"] = PROFILE
    pdf_replay_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    symbol: Literal["000001.SZ"] = "000001.SZ"
    scope_start: date
    scope_end: date
    identity_response: list[dict[str, Any]]
    reviewed_at: datetime
    queries: tuple[ReviewQuery, ...] = Field(min_length=1, max_length=64)
    documents: tuple[ReviewedDocument, ...] = Field(min_length=2, max_length=256)
    correction_population_attested: Literal[False] = False
    source_acceptance_complete: Literal[False] = False

    _reviewed = field_validator("reviewed_at")(observed_utc)

    @model_validator(mode="after")
    def closure(self) -> FinancialSourceReview:
        metadata_rows(self)
        return self


def metadata_rows(review: FinancialSourceReview) -> dict[str, dict[str, Any]]:
    """Reproduce exact closed query membership, including explicit zero pages."""
    issuer = _issuer(review.identity_response, review.symbol)
    if review.scope_start != min(p.publication_date for p in income.FILINGS.values()):
        raise ValueError("review scope must begin at the first pinned original publication")
    cursor = review.scope_start
    rows: dict[str, dict[str, Any]] = {}
    for query in review.queries:
        if query.start != cursor or query.end > review.scope_end:
            raise ValueError("financial review metadata intervals have a gap or overlap")
        if query.request != query_request(review.symbol, query.start, query.end, issuer):
            raise ValueError("financial review query differs from issuer/date scope")
        if query.capture_completed_at > review.reviewed_at:
            raise ValueError("review precedes metadata observation")
        response = query.response
        if type(response.get("totalAnnouncement")) is int and response["totalAnnouncement"] == 0:
            if (
                response.get("announcements") is not None or response.get("hasMore") is not False
                or type(response.get("totalRecordNum")) is not int or response["totalRecordNum"] != 0
                or type(response.get("totalpages")) is not int or response["totalpages"] != 0
            ):
                raise ValueError("zero metadata page does not close the requested interval")
            selected = []
        else:
            selected = _query_rows(response, review.symbol, query.start, query.end)
        for row in selected:
            identifier = row["announcementId"]
            if identifier in rows:
                raise ValueError("review metadata repeats a document identity")
            rows[identifier] = row
        cursor = query.end + timedelta(days=1)
    if cursor != review.scope_end + timedelta(days=1):
        raise ValueError("financial review metadata scope is not closed")
    if tuple(d.document_id for d in review.documents) != tuple(sorted(rows)):
        raise ValueError("review documents differ from exact observed metadata population")
    for document in review.documents:
        row = rows[document.document_id]
        publication = datetime.fromtimestamp(row["announcementTime"] / 1000, income.SHANGHAI).date()
        if document.body_observed_at > review.reviewed_at or document.body_observed_at.astimezone(income.SHANGHAI).date() < publication:
            raise ValueError("document observation/review clock precedes its source")
        for relation in document.relations:
            profile = income.FILINGS[relation.target_document_id]
            if relation.kind == "original_selected_statement":
                if document.document_id != relation.target_document_id or document.pdf.sha256 != profile.document_sha256:
                    raise ValueError("original relation differs from exact pinned document")
            elif relation.kind == "pre_original_publication" and publication >= profile.publication_date:
                raise ValueError("chronology cannot exclude a same-day or later source")
    for identifier, profile in income.FILINGS.items():
        original_row = rows.get(identifier)
        if original_row is None or original_row["announcementTitle"] != profile.title:
            raise ValueError("pinned original is missing or revised in review metadata")
        if datetime.fromtimestamp(original_row["announcementTime"] / 1000, income.SHANGHAI).date() != profile.publication_date:
            raise ValueError("pinned original publication clock differs from its source epoch")
        if document_url(original_row) != f"https://static.cninfo.com.cn/finalpage/{profile.publication_date}/{identifier}.PDF":
            raise ValueError("pinned original publication identity changed")
    return rows


def assessment(review: FinancialSourceReview, *, retained_at: datetime, decision_time: datetime) -> dict[str, Any]:
    """Report readiness without treating manual declarations as source authority."""
    observed_utc(retained_at)
    observed_utc(decision_time)
    unresolved = sorted((d.document_id, r.target_document_id) for d in review.documents for r in d.relations if r.kind == "unresolved")
    replacements = sorted((d.document_id, r.target_document_id) for d in review.documents for r in d.relations if r.kind == "declared_replacement")
    blockers = ["CORRECTION_POPULATION_NOT_ATTESTED", "SOURCE_ACCEPTANCE_NOT_ATTESTED"]
    if unresolved:
        blockers.append("UNRESOLVED_DOCUMENT_RELATIONS")
    if replacements:
        blockers.append("DECLARED_REPLACEMENT_REQUIRES_NEW_SOURCE_EPOCH")
    publications = [datetime.combine(
        datetime.fromtimestamp(row["announcementTime"] / 1000, income.SHANGHAI).date(),
        time.max, tzinfo=income.SHANGHAI,
    ).astimezone(UTC) for row in metadata_rows(review).values()]
    available_at = max(retained_at, review.reviewed_at, *publications)
    if available_at > decision_time:
        blockers.append("REVIEW_EVIDENCE_UNAVAILABLE_AT_DECISION")
    return {
        "format": "cninfo.original-income-review-assessment.v1", "review_profile": PROFILE,
        "decision_time": decision_time.isoformat(), "review_available_at": available_at.isoformat(),
        "scope_start": str(review.scope_start), "scope_end": str(review.scope_end),
        "observed_metadata_documents": len(review.documents), "target_statement_count": 2,
        "relationship_count": len(review.documents) * 2,
        "complete_body_reviews": sum(d.review_scope == "complete_body" for d in review.documents),
        "selected_page_reviews": sum(d.review_scope == "selected_statement_pages" for d in review.documents),
        "unreviewed_bodies": sum(d.review_scope == "unreviewed" for d in review.documents),
        "unresolved_relations": unresolved, "declared_replacements": replacements,
        "review_integrity": "verified", "source_admission_status": "blocked", "blockers": blockers,
        "hashes_do_not_attest_semantic_truth": True, "removed_or_future_history_attested": False,
        "historical_availability_backfilled": False, "correction_population_attested": False,
        "source_acceptance_complete": False, "canonical_published": False, "operationally_registered": False,
        "p3_complete": False, "actionable": False, "execution_authorized": False,
    }
