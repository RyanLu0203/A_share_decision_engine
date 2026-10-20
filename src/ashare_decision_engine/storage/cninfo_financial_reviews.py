"""Immutable retention and read-only readiness checks for observed source reviews."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any, Literal

from pydantic import Field, field_validator

from ashare_decision_engine.data.providers.cninfo_financial_review import (
    FinancialSourceReview,
    ReviewArtifact,
    ReviewModel,
    assessment,
    metadata_rows,
    observed_utc,
)
from ashare_decision_engine.data.providers.csmar_trading import canonical_bytes
from ashare_decision_engine.storage._decision_snapshot_io import publish_immutable_bytes
from ashare_decision_engine.storage.cninfo_financial_documents import (
    _layout,
    _read,
    replay_full_documents,
)
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef

_MAX_REVIEW = 2_097_152
_MAX_ARTIFACT = 20_971_520
_MAX_TOTAL = 134_217_728


class RetainedFinancialReview(ReviewModel):
    format: Literal["cninfo.original-income-retained-review.v1"] = "cninfo.original-income-retained-review.v1"
    review_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    review_reference: ManifestRef
    pdf_replay_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    retained_at: datetime
    retained_artifact_count: int = Field(gt=0)
    retained_artifact_bytes: int = Field(gt=0, le=_MAX_TOTAL)
    source_acceptance_complete: Literal[False] = False
    correction_population_attested: Literal[False] = False
    canonical_published: Literal[False] = False
    operationally_registered: Literal[False] = False
    p3_complete: Literal[False] = False
    actionable: Literal[False] = False
    execution_authorized: Literal[False] = False

    _retained = field_validator("retained_at")(observed_utc)


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _bundle(digest: str) -> str:
    ManifestRef(path="source.json", sha256=digest)
    return f"bronze/provider=cninfo/financial-source-reviews/review_sha256={digest}"


def _reference(digest: str) -> ManifestRef:
    ManifestRef(path="manifest.json", sha256=digest)
    return ManifestRef(
        path=f"_metadata/financial-source-reviews/receipt_sha256={digest}/manifest.json", sha256=digest,
    )


def _artifacts(review: FinancialSourceReview) -> tuple[ReviewArtifact, ...]:
    return tuple(a for d in review.documents for a in (d.pdf, *d.evidence))


def _blob(review_sha: str, artifact: ReviewArtifact) -> str:
    return f"{_bundle(review_sha)}/files/{artifact.sha256}{PurePosixPath(artifact.path).suffix}"


def _review(raw: bytes) -> FinancialSourceReview:
    value = FinancialSourceReview.model_validate_json(raw)
    if canonical_bytes(value.model_dump(mode="json")) != raw:
        raise ValueError("financial source review must use canonical JSON")
    return value


def _verify_source(root: Path, review: FinancialSourceReview) -> None:
    # The original source's bounded parser and native clocks remain mandatory.
    replay = replay_full_documents(root, review.pdf_replay_sha256)
    if review.reviewed_at < datetime.fromisoformat(replay["full_documents_retained_at"].replace("Z", "+00:00")):
        raise ValueError("review precedes the retained original-source evidence")
    originals = {d["document_id"]: d["document_reference"]["sha256"] for d in replay["documents"]}
    if any(d.pdf.sha256 != originals[d.document_id] for d in review.documents if d.document_id in originals):
        raise ValueError("review PDF differs from original native source epoch")


def _content(artifact: ReviewArtifact, raw: bytes) -> None:
    if _sha(raw) != artifact.sha256:
        raise ValueError("review artifact checksum differs")
    suffix = PurePosixPath(artifact.path).suffix
    if suffix == ".pdf" and not raw.startswith(b"%PDF-"):
        raise ValueError("review body is not a PDF")
    if suffix == ".png" and not raw.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValueError("review image is not a PNG")
    if suffix == ".json":
        # Evidence declarations are retained exactly. Their nested historical
        # references do not silently become current implementation attestations.
        import json

        value = json.loads(raw)
        if not isinstance(value, dict) or not str(value.get("format", "")).startswith("cninfo."):
            raise ValueError("review JSON must be an explicit CNINFO evidence declaration")


def _retained(
    review: FinancialSourceReview, review_sha: str, retained_at: datetime, blobs: dict[str, bytes],
) -> RetainedFinancialReview:
    if retained_at < review.reviewed_at:
        raise ValueError("review retention precedes semantic evidence")
    return RetainedFinancialReview(
        review_sha256=review_sha,
        review_reference=ManifestRef(path=f"{_bundle(review_sha)}/source.json", sha256=review_sha),
        pdf_replay_sha256=review.pdf_replay_sha256,
        retained_at=retained_at, retained_artifact_count=len(blobs),
        retained_artifact_bytes=sum(len(b) for b in blobs.values()),
    )


def _bytes(value: RetainedFinancialReview) -> bytes:
    return canonical_bytes(value.model_dump(mode="json"))


def _decode(raw: bytes) -> RetainedFinancialReview:
    value = RetainedFinancialReview.model_validate_json(raw)
    if _bytes(value) != raw:
        raise ValueError("financial source review receipt is not canonical")
    return value


def _load_blobs(root: Path, review: FinancialSourceReview, review_sha: str, *, staging: bool) -> dict[str, bytes]:
    layout = _layout(root)
    blobs: dict[str, bytes] = {}
    total = 0
    for artifact in _artifacts(review):
        target = _blob(review_sha, artifact)
        if target in blobs:
            continue
        path = root / artifact.path if staging else layout.root / target
        raw = _read(path, _MAX_ARTIFACT)
        _content(artifact, raw)
        total += len(raw)
        if total > _MAX_TOTAL:
            raise ValueError("financial review retained corpus exceeds profile budget")
        blobs[target] = raw
    return blobs


def retain_financial_review(root: Path, input_path: Path) -> dict[str, Any]:
    """Validate all staging inputs, then retain immutable review bytes and files."""
    raw = _read(input_path, _MAX_REVIEW)
    review = _review(raw)
    digest = _sha(raw)
    layout = _layout(root)
    origin = layout.root / _bundle(digest) / "retention.json"
    _verify_source(root, review)
    # A completed retry needs only the portable retained data. The first call
    # validates the entire staging corpus before publishing any review bytes.
    if origin.exists():
        first = _decode(_read(origin, _MAX_REVIEW))
        reference = _reference(_sha(_bytes(first)))
        _replay(root, first, reference, require_final=False)
        publish_immutable_bytes(root=layout.root, target=layout.root / reference.path, payload=_bytes(first))
        return _replay(root, first, reference)
    blobs = _load_blobs(root, review, digest, staging=True)
    value = _retained(review, digest, datetime.now(UTC), blobs)
    receipt_raw = _bytes(value)
    publish_immutable_bytes(root=layout.root, target=layout.root / value.review_reference.path, payload=raw)
    for target, content in blobs.items():
        publish_immutable_bytes(root=layout.root, target=layout.root / target, payload=content)
    publish_immutable_bytes(root=layout.root, target=origin, payload=receipt_raw)
    # Exact retries recover the first clock; competing different origin bytes
    # fail closed at immutable publication and can be retried explicitly.
    first = _decode(_read(origin, _MAX_REVIEW))
    if first.model_dump(exclude={"retained_at"}) != value.model_dump(exclude={"retained_at"}):
        raise ValueError("financial review first-retention identity conflicts")
    reference = _reference(_sha(_bytes(first)))
    publish_immutable_bytes(root=layout.root, target=layout.root / reference.path, payload=_bytes(first))
    return _replay(root, first, reference)


def _replay(
    root: Path, value: RetainedFinancialReview, reference: ManifestRef, *, require_final: bool = True,
) -> dict[str, Any]:
    layout = _layout(root)
    if value.review_reference != ManifestRef(path=f"{_bundle(value.review_sha256)}/source.json", sha256=value.review_sha256):
        raise ValueError("review source reference differs from its exact bundle")
    raw = _read(layout.root / value.review_reference.path, _MAX_REVIEW)
    if _sha(raw) != value.review_sha256:
        raise ValueError("retained review source changed")
    review = _review(raw)
    _verify_source(root, review)
    blobs = _load_blobs(root, review, value.review_sha256, staging=False)
    expected = _retained(review, value.review_sha256, value.retained_at, blobs)
    if expected != value or value.pdf_replay_sha256 != review.pdf_replay_sha256:
        raise ValueError("review counts, source epoch, authority or retention identity changed")
    encoded = _bytes(value)
    if reference != _reference(_sha(encoded)) or _read(layout.root / _bundle(value.review_sha256) / "retention.json", _MAX_REVIEW) != encoded:
        raise ValueError("review first-retention identity changed")
    # Replay never repairs a missing final receipt.
    if require_final and _read(layout.root / reference.path, _MAX_REVIEW) != encoded:
        raise ValueError("retained review final receipt changed")
    return {**value.model_dump(mode="json"), "reference": reference.model_dump(mode="json")}


def replay_financial_review(root: Path, receipt_sha: str) -> dict[str, Any]:
    reference = _reference(receipt_sha)
    raw = _read(_layout(root).root / reference.path, _MAX_REVIEW)
    if _sha(raw) != receipt_sha:
        raise ValueError("financial review receipt checksum differs")
    return _replay(root, _decode(raw), reference)


def assess_financial_review(root: Path, receipt_sha: str, *, decision_time: datetime) -> dict[str, Any]:
    """Read-only review/clock assessment; this profile cannot admit a source."""
    replay = replay_financial_review(root, receipt_sha)
    value = _decode(canonical_bytes({k: v for k, v in replay.items() if k != "reference"}))
    raw = _read(_layout(root).root / value.review_reference.path, _MAX_REVIEW)
    review = _review(raw)
    metadata_rows(review)
    return {**assessment(review, retained_at=value.retained_at, decision_time=decision_time),
            "retained_review_reference": replay["reference"], "source_review_sha256": value.review_sha256}
