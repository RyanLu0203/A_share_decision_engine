"""Revisit late EOD inputs on a page visit, never on a timer or a model request."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from ashare_decision_engine.data.providers.diagnosis_panel import STATUS
from ashare_decision_engine.features.entry_conditions import RULES
from ashare_decision_engine.orchestration.diagnosis_market import SHANGHAI
from ashare_decision_engine.reporting.diagnosis_evidence import Row

VERSION = "late-close-review.v1"
# Shanghai time. 17:30 is ChinaBond's stated publication time. The other
# checkpoints are local retry limits, not publication guarantees.
CHECKPOINTS = ((0, time(17, 30)), (0, time(19, 30)), (0, time(22)), (1, time(8)))


def scope(center: Row) -> list[str]:
    return sorted(set(center["details"]) | set(center.get("research", {})))


def missing_market(center: Row) -> set[str]:
    return {
        f"{row['provider']}@{row['day']}"
        for row in center["sources"]
        if row["provider"] in {STATUS, "chinabond"} and row["error"]
    }


def missing(center: Row, *, late_only: bool = False) -> set[str]:
    """Only look for facts that may arrive after 15:30. A failed gate isn't a missing feed."""
    gaps = missing_market(center)
    for symbol in scope(center):
        detail = center["details"].get(symbol, {})
        close = detail.get("fields", {}).get("close_cny", {})
        if len(close.get("support", [])) < RULES["minCloseSources"]:
            gaps.add(f"{symbol}/close")
        if len(detail.get("bars", {})) < 20:
            gaps.add(f"{symbol}/amount")
        # Dated financing may be structurally unavailable. It can block a downgrade
        # but shouldn't cause retries every evening by itself.
        if late_only:
            continue
        if detail.get("disclosures") is None:
            gaps.add(f"{symbol}/notices")
        if center["reports"][symbol]["activity"]["marginChange"] is None:
            gaps.add(f"{symbol}/margin")
    return gaps


def next_check(
    center: Row,
    history: list[Row],
    bundle: str,
    count: int,
    watch: str | None,
) -> datetime | None:
    """Use the latest attempt for this exact archive, including unsuccessful refreshes."""
    day = center["market"]["day"]
    if (
        day != center["through"]
        or center.get("agents")
        or center.get("documents")
        or any("sentiment" in row for row in center.get("research", {}).values())
        or len(set(scope(center)) - {watch}) > count
    ):
        return None
    starts = [
        datetime.fromisoformat(entry["started"])
        for entry in history
        if entry["through"] == day and entry["bundle"] == bundle
    ]
    if not starts or not missing(center, late_only=True):
        return None
    last = max(starts)
    session = date.fromisoformat(day)
    for offset, at in CHECKPOINTS:
        boundary = datetime.combine(session + timedelta(days=offset), at, SHANGHAI)
        if last < boundary:
            return boundary
    return None


def improves(old: Row, fresh: Row, run: Row) -> bool:
    """Keep a trace of every attempt. Promote only a strict reduction in missing inputs."""
    before, after = missing(old), missing(fresh)
    run.update(
        missingBefore=sorted(before),
        missingAfter=sorted(after),
        attemptedReviews={k: v["sha"] for k, v in fresh["details"].items()},
        attemptedContexts={k: v["sha"] for k, v in fresh.get("research", {}).items()},
    )
    if (
        old["market"]["days"] != fresh["market"]["days"]
        or old["through"] != fresh["through"]
        or not set(scope(old)) <= set(scope(fresh))
        or old["market"]["quoted"] > fresh["market"]["quoted"]
        or old["market"]["complete"] > fresh["market"]["complete"]
        or not after < before
    ):
        return False
    for symbol, row in old.get("research", {}).items():
        current = fresh.get("research", {}).get(symbol)
        if not current or (row["news"]["items"] and not current["news"]["items"]):
            return False
        for period in ("day", "month", "year"):
            if row["candles"][period]["current"] and not current["candles"][period]["current"]:
                return False
    return True
