"""Advance one completed civil month through the existing public warehouse and C model."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING

from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.features.fiscal import anchor
from ashare_decision_engine.orchestration.diagnosis_market import SHANGHAI
from ashare_decision_engine.reporting.diagnosis_evidence import Row, save_receipt
from ashare_decision_engine.storage.layout import LakeLayout

if TYPE_CHECKING:
    from pathlib import Path

GROUP = "diagnosis-months"


def target(through: date, now: datetime) -> str:
    """Never ask the monthly provider for an unfinished Shanghai calendar month."""
    if now.utcoffset() is None or through > now.astimezone(SHANGHAI).date():
        raise ValueError("invalid monthly cutoff")
    following = min(through + timedelta(days=1), now.astimezone(SHANGHAI).date())
    return (following.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")


def _statements(
    layout: LakeLayout, market: str, day: date, refs: Row, emit: Callable[[Row], None]
) -> None:
    from ashare_decision_engine.orchestration import (
        annual_review,
        monthly_quality,
        monthly_valuation,
        quality_review,
    )
    from ashare_decision_engine.storage import annual_review as annual_store
    from ashare_decision_engine.storage import quality_review as quality_store

    early = day.month <= 4
    fy = anchor(day, before_filing_deadline=early).year
    review = annual_review.collect(
        layout, scope=None, receipt=market, year=fy, early=early, progress=emit
    )
    refs["annual"] = annual_store.archive_review(layout, review)
    if any(a.error and a.provider == annual_review.INDUSTRY for a in review.attempts):
        refs["initialAnnual"] = refs["annual"]
        review = annual_review.retry_industry(review, emit)
        refs["annual"] = annual_store.archive_review(layout, review)
    value = monthly_valuation.build_report(
        layout,
        as_of=review.available_at,
        scope=None,
        receipt=market,
        refs=None,
        public_receipt=refs["annual"],
    )
    refs["valuation"] = monthly_valuation.archive(layout, value)
    if not any(r["ranking"] for r in value["rows"]):
        raise ValueError("no comparable valuation")
    quality = quality_review.collect(layout, refs["valuation"], emit)
    refs["statements"] = quality_store.archive_review(layout, quality)
    result = monthly_quality.build_report(
        layout, valuation=refs["valuation"], receipt=refs["statements"], as_of=quality.available_at
    )
    refs["quality"] = monthly_quality.archive(layout, result)
    if result["trade_date"] != day.isoformat() or not any(
        r["score"] is not None for r in result["rows"]
    ):
        raise ValueError("empty or mismatched quality snapshot")


def rollover(
    layout: LakeLayout, month: str, *, emit: Callable[[Row], None] = lambda _: None
) -> Row:
    """A partial data pull is auditable but an unusable month is never promoted."""
    from ashare_decision_engine.orchestration import diagnosis_tape, monthly_review
    from ashare_decision_engine.storage import public_research, research_warehouse

    stamp = datetime.now(UTC)
    refs: Row = {}
    stage = "MONTH"
    passed = False
    day = None
    try:
        for result in monthly_review.monthly_events(
            month, market_timeout=monthly_review.ROLLOVER_TIMEOUT
        ):
            if result["stage"] == "FINAL":
                break
            emit(result)
        else:
            raise ValueError("month not completed")
        refs["market"] = public_research.save_research(layout, result)
        emit(dict(stage="SAVED", market=refs["market"], month=month, status=result["status"]))
        if (
            result["month"] != month
            or result["status"] in {"CONFLICT", "UNAVAILABLE"}
            or not result["main_board"]
            or not result["indicators"]
        ):
            raise ValueError("missing or conflicting monthly data")
        day = date.fromisoformat(result["trade_date"])
        stage = "WAREHOUSE"
        if research_warehouse.sync(layout, refs["market"])["failed"]:
            raise ValueError("market receipt not verified")
        stage = "STATEMENTS"
        with ThreadPoolExecutor(max_workers=1) as worker:
            tape = worker.submit(diagnosis_tape.capture, layout.reports, refs["market"], emit=emit)
            try:
                _statements(layout, refs["market"], day, refs, emit)
            finally:
                refs["tape"] = tape.result().stem
        passed = True
    finally:
        audit = dict(
            version="diagnosis-month.v1",
            month=month,
            day=day.isoformat() if day else None,
            started=stamp.isoformat(),
            observed=datetime.now(UTC).isoformat(),
            error=None if passed else stage,
            inputs=refs,
            **PERMISSIONS,
        )
        receipt: Path = save_receipt(layout.reports, GROUP, audit)
        emit(
            {**audit, "stage": "MONTH_READY" if passed else "MONTH_FAILED", "receipt": receipt.stem}
        )
    return dict(
        month=month,
        day=audit["day"],
        quality=refs["quality"],
        tape=refs["tape"],
        receipt=receipt.stem,
    )
