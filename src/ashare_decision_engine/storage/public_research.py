"""Immutable research evidence and deterministic offline replay of both query paths."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

from ashare_decision_engine.orchestration.monthly_review import build_month
from ashare_decision_engine.orchestration.public_research import build_stock
from ashare_decision_engine.orchestration.quote_race import QuoteAttempt
from ashare_decision_engine.reporting.public_research import render_month_csv, render_research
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


def receipt_path(layout: LakeLayout, sha: str) -> Path:
    require_sha256(sha, field_name="receipt")
    return layout.reports / "public-research" / f"{sha}.json"


def verify_receipt(raw: bytes) -> dict[str, Any]:
    data: dict[str, Any] = strict_json_object(raw)
    start = datetime.fromisoformat(data["started_at"])
    end = datetime.fromisoformat(data["decision_time"])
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
    if data["kind"] == "month":
        rebuilt = build_month(
            data["month"],
            data["with_tushare"],
            start,
            end,
            attempts,
            market_timeout=data["market_timeout_seconds"],
        )
    elif data["kind"] == "stock":
        rebuilt = build_stock(
            data["symbol"], date.fromisoformat(data["trade_date"]), start, end, attempts
        )
    else:
        raise ValueError("unrecognized receipt type")
    if canonical_json_bytes(rebuilt) != raw:
        raise ValueError("research receipt did not replay")
    return rebuilt


def save_research(layout: LakeLayout, report: dict[str, Any]) -> str:
    raw = canonical_json_bytes(report)
    verified = verify_receipt(raw)
    sha = sha256_bytes(raw)
    target = receipt_path(layout, sha)
    layout.root.mkdir(parents=True, exist_ok=True)
    root = resolve_existing_root(layout.root)
    publish_immutable_bytes(root=root, target=target, payload=raw)
    publish_immutable_bytes(
        root=root, target=target.with_suffix(".md"), payload=render_research(verified, sha).encode()
    )
    if verified.get("main_board"):
        publish_immutable_bytes(
            root=root,
            target=target.with_suffix(".csv"),
            payload=render_month_csv(verified).encode(),
        )
    return sha


def load_research(layout: LakeLayout, sha: str) -> dict[str, Any]:
    _, raw = read_regular_file_without_symlinks(receipt_path(layout, sha))
    if sha256_bytes(raw) != sha:
        raise ValueError("research receipt digest mismatch")
    return verify_receipt(raw)
