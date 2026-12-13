"""Content-addressed research receipts. No SQL server or provider session is needed."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.orchestration.quote_intake import build_review
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.reporting.quote_review import render_review
from ashare_decision_engine.storage._decision_snapshot_io import (
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
    strict_json_object,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes


def _path(layout: LakeLayout, sha: str) -> Path:
    require_sha256(sha, field_name="receipt")
    return layout.reports / "public-quotes" / f"{sha}.json"


def verify_receipt(raw: bytes) -> dict[str, Any]:
    """Recompute selection from normalized observations, never re-query a provider."""
    data: dict[str, Any] = strict_json_object(raw)
    attempts = [
        QuoteAttempt(
            row["provider"],
            datetime.fromisoformat(row["started_at"]),
            datetime.fromisoformat(row["observed_at"]),
            row["elapsed_ms"],
            row["values"],
            row["error"],
        )
        for row in data["attempts"]
    ]
    rebuilt = build_review(
        data["symbol"],
        date.fromisoformat(data["trade_date"]),
        datetime.fromisoformat(data["started_at"]),
        datetime.fromisoformat(data["decision_time"]),
        attempts,
        policy=data["policy"],
    )
    if canonical_json_bytes(rebuilt) != raw:
        raise ValueError("quote review did not replay")
    return rebuilt


def save_review(layout: LakeLayout, review: dict[str, Any]) -> tuple[str, Path]:
    raw = canonical_json_bytes(review)
    verify_receipt(raw)
    sha = sha256_bytes(raw)
    target = _path(layout, sha)
    layout.root.mkdir(parents=True, exist_ok=True)
    root = resolve_existing_root(layout.root)
    publish_immutable_bytes(root=root, target=target, payload=raw)
    publish_immutable_bytes(
        root=root, target=target.with_suffix(".md"), payload=render_review(review, sha).encode()
    )
    return sha, target


def load_review(layout: LakeLayout, sha: str) -> dict[str, Any]:
    _, raw = read_regular_file_without_symlinks(_path(layout, sha))
    if sha256_bytes(raw) != sha:
        raise ValueError("quote receipt digest mismatch")
    return verify_receipt(raw)
