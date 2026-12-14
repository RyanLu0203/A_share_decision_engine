"""Content-addressed public FY receipts. Separate from accepted statement histories."""

from __future__ import annotations

from datetime import date, datetime

from ashare_decision_engine.orchestration.annual_review import Review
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


def _payload(review: Review) -> bytes:
    return canonical_json_bytes(review.model_dump(mode="json"))


def archive_review(layout: LakeLayout, review: Review) -> str:
    raw = _payload(review)
    Review.model_validate_json(raw).parse()
    digest = sha256_bytes(raw)
    publish_immutable_bytes(
        root=resolve_existing_root(layout.root),
        target=layout.reports / "annual-research" / f"{digest}.json",
        payload=raw,
    )
    return digest


def load_review(
    layout: LakeLayout,
    digest: str,
    *,
    market_receipt: str,
    trade_date: date,
    market_available: datetime,
    as_of: datetime,
) -> Review:
    require_sha256(digest, field_name="annual receipt")
    _, raw = read_regular_file_without_symlinks(
        layout.reports / "annual-research" / f"{digest}.json"
    )
    if sha256_bytes(raw) != digest:
        raise ValueError("annual receipt digest mismatch")
    review = Review.model_validate_json(raw)
    if (
        review.market_receipt != market_receipt
        or review.trade_date != trade_date
        or not market_available
        <= review.started_at
        <= review.available_at
        <= aware_utc(as_of, field_name="as_of")
        or raw != _payload(review)
    ):
        raise ValueError("annual receipt is not available for this exact monthly version and clock")
    return review
