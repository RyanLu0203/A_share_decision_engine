"""Revisit late EOD inputs on a page visit, never on a timer or a model request."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal

from ashare_decision_engine.data.providers.diagnosis_panel import STATUS
from ashare_decision_engine.data.research_review import MULTIPLE_TOLERANCE
from ashare_decision_engine.features.entry_conditions import RULES
from ashare_decision_engine.orchestration.diagnosis_market import SHANGHAI
from ashare_decision_engine.reporting.diagnosis_evidence import Row

VERSION = "late-close-review.v2"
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
        if len(set(close.get("support", []))) < RULES["minCloseSources"]:
            gaps.add(f"{symbol}/close")
        facts = center.get("research", {}).get(symbol, {}).get("prices", {})
        if len(detail.get("bars", {})) < 20 and not facts.get("amount20"):
            gaps.add(f"{symbol}/amount")
        if facts.get("provisional"):
            gaps.add(f"{symbol}/confirmation")
        if facts and facts.get("coverage", 0) < 61:
            gaps.add(f"{symbol}/adjustment")
        if "flow" in detail and len(detail["flow"]) < 5:
            gaps.add(f"{symbol}/orders")
        # Dated financing may be structurally unavailable. It can block a downgrade
        # but shouldn't cause retries every evening by itself.
        if late_only:
            continue
        if detail.get("disclosures") is None:
            gaps.add(f"{symbol}/notices")
        if center["reports"][symbol]["activity"]["marginChange"] is None:
            gaps.add(f"{symbol}/margin")
    return gaps


# These are independent public inputs. A gain in one must not mask losing another.
_ACTIVITY = ("participation", "marginChange", "orders")


def reusable_reviews(center: Row) -> dict[str, str]:
    """Pin complete same-session reviews; contexts remain bound to the new panel."""
    result = {}
    market = center["market"]
    for symbol, review in center["details"].items():
        activity = center["reports"][symbol]["activity"]
        support = review["fields"].get("close_cny", {}).get("support", [])
        if (
            all(activity.get(k) is not None for k in _ACTIVITY)
            and len(set(support)) >= RULES["minCloseSources"]
            and review["trade_date"] == market["day"]
            and review["days"] == market["days"][-20:]
            and len(review["bars"]) == 20
            and len(review["flow"]) == 5
            and review["disclosures"] is not None
            and not review["conflicts"]
            and not review["withheld"]
            and review["status"] in {"COMPLETE", "PARTIAL"}
        ):
            result[symbol] = review["sha"]
    return result


def keep_detail(old: Row, latest: Row) -> bool:
    """Retain the complete original review if a service failure removes its trading amounts."""
    if (
        len(old.get("bars", {})) != 20
        or latest.get("bars")
        or any(old[k] != latest[k] for k in ("symbol", "trade_date", "days"))
        or old["disclosures"] is None
        or old["disclosures"] != latest["disclosures"]
        or old["flow"] != latest["flow"]
        or any(r["conflicts"] or r["withheld"] or r.get("barConflicts") for r in (old, latest))
        or any(r["status"] not in {"COMPLETE", "PARTIAL"} for r in (old, latest))
    ):
        return False
    if any(
        len(set(r["fields"].get("close_cny", {}).get("support", []))) < RULES["minCloseSources"]
        for r in (old, latest)
    ):
        return False
    if not any(
        a["provider"] == "baostock"
        and a["error"] in ("FETCH_FAILED", "TIMEOUT", "WORKER_EXIT", "START_FAILED")
        for a in latest["attempts"]
    ):
        return False
    if any(
        day not in old["margin"]
        or row["values"] != old["margin"][day]["values"]
        or row["error"] != old["margin"][day]["error"]
        for day, row in latest["margin"].items()
    ):
        return False
    for name, field in latest["fields"].items():
        # Only provider rounding of like-for-like valuation multiples is tolerated.
        tolerance = MULTIPLE_TOLERANCE if name in ("pe_ttm", "pb_mrq", "ps_ttm") else Decimal(0)
        if (
            name not in old["fields"]
            or abs(Decimal(field["value"]) - Decimal(old["fields"][name]["value"])) > tolerance
        ):
            return False
    return True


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


def _strict_gain(before: set[str], after: set[str]) -> bool:
    """Missing, rounded and confirmed amounts have strictly increasing evidence quality."""

    def loss(gaps: set[str]) -> dict[str, int]:
        result: dict[str, int] = {}
        for name in gaps:
            if name.endswith("/confirmation"):
                result.setdefault(name.removesuffix("/confirmation") + "/amount", 1)
            else:
                result[name] = 2
        return result

    old, new = loss(before), loss(after)
    return old != new and all(value <= old.get(k, 0) for k, value in new.items())


def improves(old: Row, fresh: Row, run: Row) -> bool:
    """Keep a trace of every attempt. Promote only a strict reduction in missing inputs."""
    before, after = missing(old), missing(fresh)
    retained = run.get("retainedReviews", {})
    losses = [
        f"{symbol}/{key}"
        for symbol in scope(old)
        for key in _ACTIVITY
        if old["reports"][symbol]["activity"].get(key) is not None
        and fresh.get("reports", {}).get(symbol, {}).get("activity", {}).get(key) is None
    ]
    run.update(
        lostActivity=losses,
        missingBefore=sorted(before),
        missingAfter=sorted(after),
        attemptedReviews={k: v["sha"] for k, v in fresh["details"].items() if k not in retained},
        attemptedContexts={k: v["sha"] for k, v in fresh.get("research", {}).items()},
    )
    if (
        old["market"]["days"] != fresh["market"]["days"]
        or old["through"] != fresh["through"]
        or not set(scope(old)) <= set(scope(fresh))
        or old["market"]["quoted"] > fresh["market"]["quoted"]
        or old["market"]["complete"] > fresh["market"]["complete"]
        or any(fresh["details"].get(k, {}).get("sha") != v for k, v in retained.items())
        or losses
        or not _strict_gain(before, after)
    ):
        return False
    for symbol, row in old.get("research", {}).items():
        current = fresh.get("research", {}).get(symbol)
        if (
            not current
            or (row["news"]["items"] and not current["news"]["items"])
            or row.get("prices", {}).get("coverage", 0)
            > current.get("prices", {}).get("coverage", 0)
        ):
            return False
        for period in ("day", "month", "year"):
            if row["candles"][period]["current"] and not current["candles"][period]["current"]:
                return False
    return True
