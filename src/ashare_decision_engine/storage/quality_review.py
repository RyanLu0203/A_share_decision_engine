"""Immutable source receipts for observed annual quality research."""

from __future__ import annotations

from datetime import date, datetime

from ashare_decision_engine.orchestration.quality_review import QualityReview
from ashare_decision_engine.storage._decision_snapshot_io import (
    aware_utc,
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes


def _payload(review: QualityReview) -> bytes:
    return canonical_json_bytes(review.model_dump(mode="json"))


def archive_review(layout: LakeLayout, review: QualityReview) -> str:
    raw = _payload(review)
    QualityReview.model_validate_json(raw).parse()
    digest = sha256_bytes(raw)
    publish_immutable_bytes(
        root=resolve_existing_root(layout.root),
        target=layout.reports / "quality-inputs" / f"{digest}.json",
        payload=raw,
    )
    return digest


def load_review(
    layout: LakeLayout,
    digest: str,
    *,
    valuation: str,
    trade_date: date,
    valuation_at: datetime,
    as_of: datetime,
) -> QualityReview:
    require_sha256(digest, field_name="quality receipt")
    _, raw = read_regular_file_without_symlinks(
        layout.reports / "quality-inputs" / f"{digest}.json"
    )
    if sha256_bytes(raw) != digest:
        raise ValueError("quality receipt digest mismatch")
    review = QualityReview.model_validate_json(raw)
    if (
        review.valuation_sha256 != valuation
        or review.trade_date != trade_date
        or not valuation_at
        <= review.started_at
        <= review.available_at
        <= aware_utc(as_of, field_name="as_of")
        or _payload(review) != raw
    ):
        raise ValueError("quality receipt unavailable for this valuation and cutoff")
    return review
