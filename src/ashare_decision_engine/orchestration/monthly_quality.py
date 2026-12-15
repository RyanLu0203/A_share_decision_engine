"""Join annual diagnostics to fixed valuation lists and replay the entire evidence chain."""

from __future__ import annotations

from collections import Counter
from datetime import UTC, date, datetime
from typing import Any

from ashare_decision_engine.features.financial_quality import POLICY, score_quality
from ashare_decision_engine.features.quality_inputs import COLUMNS
from ashare_decision_engine.orchestration.quality_review import verified_valuation
from ashare_decision_engine.reporting.financial_quality import render_quality
from ashare_decision_engine.storage._decision_snapshot_io import (
    aware_utc,
    canonical_json_bytes,
    publish_immutable_bytes,
    read_regular_file_without_symlinks,
    require_sha256,
    resolve_existing_root,
    strict_json_object,
    utc_text,
)
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes
from ashare_decision_engine.storage.quality_review import load_review


def _summary(rows: list[dict[str, Any]]) -> dict[str, int]:
    return {
        "total": len(rows),
        "scored": sum(r["score"] is not None for r in rows),
        **{
            state: sum(r["screen"] == state for r in rows)
            for state in ("PASS", "FAIL", "UNKNOWN", "EXCLUDED")
        },
        "profitable_pass": sum(r["screen"] == "PASS" and r["profitable"] is True for r in rows),
        **{
            k + "_failed": sum(r["checks"][k] is False for r in rows)
            for k in ("cfo", "accruals", "leverage")
        },
    }


def build_report(
    layout: LakeLayout, *, valuation: str, receipt: str, as_of: datetime
) -> dict[str, Any]:
    cutoff = aware_utc(as_of, field_name="as_of")
    if cutoff > datetime.now(UTC):
        raise ValueError("future quality cutoff")
    baseline = verified_valuation(layout, valuation)
    day = date.fromisoformat(baseline["trade_date"])
    review = load_review(
        layout,
        receipt,
        valuation=valuation,
        trade_date=day,
        valuation_at=datetime.fromisoformat(baseline["as_of"]),
        as_of=cutoff,
    )
    if review.early != (baseline["public_inputs"]["policy"] == "public-annual.before-deadline.v1"):
        raise ValueError("quality and valuation fiscal policies disagree")
    rows = score_quality(baseline["rows"], review.parse(), day, early=review.early)
    ranked = [r for r in rows if r["valuation"]]
    bp = [r for r in ranked if r["valuation"]["bp_selected"]]
    blend = [r for r in ranked if r["valuation"]["blend3_selected"]]
    both = [r for r in blend if r["valuation"]["bp_selected"]]
    public = baseline["public_inputs"]
    issues = Counter(k for r in rows for k in r["issues"])
    degraded = []
    if baseline["market"]["status"] != "COMPLETE":
        degraded.append("MARKET_PARTIAL")
    if (
        baseline["status"] != "RANKED"
        or any(s["error"] for s in public["sources"])
        or any("CONFLICT" in k for k in public["field_counts"])
    ):
        degraded.append("VALUATION_PARTIAL")
    if any(a.error for a in review.attempts):
        degraded.append("SOURCE_FAILED")
    if any(k.startswith(("UNBALANCED.", "INVALID_DATE.")) or "CONFLICT" in k for k in issues):
        degraded.append("REJECTED_EVIDENCE")
    if not any(r["score"] is not None for r in rows):
        degraded.append("NO_SCORE")
    return {
        "format": "monthly-quality-observed.v1",
        "policy": POLICY,
        "trade_date": day.isoformat(),
        "as_of": utc_text(cutoff),
        "valuation_sha256": valuation,
        "valuation_as_of": baseline["as_of"],
        "market": baseline["market"],
        "market_sources": baseline["sources"],
        "valuation_inputs": public,
        "quality_receipt_sha256": receipt,
        "available_at": utc_text(review.available_at),
        "started_at": utc_text(review.started_at),
        "vendor": "Eastmoney",
        "columns": COLUMNS,
        "sources": [
            {**a.model_dump(mode="json", exclude={"values"}), "rows": len(a.values)}
            for a in review.attempts
        ],
        "status": "PARTIAL" if degraded else "COMPLETE",
        "warnings": degraded,
        "coverage": {
            k: _summary(group)
            for k, group in (
                ("main_board", rows),
                ("ranked", ranked),
                ("bp", bp),
                ("blend3", blend),
                ("both", both),
            )
        },
        "metric_coverage": {
            k: sum(r["metrics"][k] is not None for r in rows) for k in rows[0]["metrics"]
        },
        "crosschecks": dict(
            Counter(k + "." + v for r in rows for k, v in r["evidence"]["crosschecks"].items())
        ),
        "issues": dict(issues),
        "policy_use_authorized": False,
        "historical_signal_authorized": False,
        "independent_statement_verification": False,
        "execution_authorized": False,
        "actionable": False,
        "rows": rows,
    }


def archive(layout: LakeLayout, report: dict[str, Any]) -> str:
    raw = canonical_json_bytes(report)
    digest = sha256_bytes(raw)
    for suffix, payload in (("json", raw), ("csv", render_quality(report, digest))):
        publish_immutable_bytes(
            root=resolve_existing_root(layout.root),
            target=layout.reports / "monthly-quality" / f"{digest}.{suffix}",
            payload=payload,
        )
    return digest


def replay(layout: LakeLayout, digest: str) -> dict[str, Any]:
    require_sha256(digest, field_name="quality report")
    folder = layout.reports / "monthly-quality"
    _, raw = read_regular_file_without_symlinks(folder / f"{digest}.json")
    if sha256_bytes(raw) != digest:
        raise ValueError("damaged quality report")
    saved: dict[str, Any] = strict_json_object(raw)
    rebuilt = build_report(
        layout,
        valuation=saved["valuation_sha256"],
        receipt=saved["quality_receipt_sha256"],
        as_of=datetime.fromisoformat(saved["as_of"]),
    )
    if canonical_json_bytes(rebuilt) != raw:
        raise ValueError("quality failed replay")
    _, csv = read_regular_file_without_symlinks(folder / f"{digest}.csv")
    if csv != render_quality(rebuilt, digest):
        raise ValueError("quality CSV failed replay")
    return rebuilt
