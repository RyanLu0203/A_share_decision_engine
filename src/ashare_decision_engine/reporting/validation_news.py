"""Read existing locally archived research receipts only. This module cannot request a model."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from typing import Any

from ashare_decision_engine.backtest.validation_plan import HORIZONS, ZONE
from ashare_decision_engine.features import event_comparison, event_research, validation_events
from ashare_decision_engine.orchestration import diagnosis_agent as agent
from ashare_decision_engine.orchestration import diagnosis_sentiment as headlines
from ashare_decision_engine.orchestration.diagnosis_detail import load_detail
from ashare_decision_engine.orchestration.diagnosis_market import Panel
from ashare_decision_engine.reporting import diagnosis_agent_audit as audit
from ashare_decision_engine.reporting import diagnosis_opinions as opinions
from ashare_decision_engine.reporting.diagnosis_center import restore
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report
from ashare_decision_engine.reporting.diagnosis_research import research
from ashare_decision_engine.storage.layout import LakeLayout


def _verified(layout: LakeLayout, sha: str) -> tuple[Row, Row, Row]:
    raw = read_report(layout.reports, opinions.GROUP, sha)
    data = restore(layout, raw["bundle"], replay=True)
    item = opinions.replay(layout, sha, base=data)
    sym = item["symbol"]
    center = data["center"]
    detail = center["details"].get(sym)
    if item["detail"] != (detail or {}).get("sha"):
        detail = load_detail(
            layout, item["detail"], days=center["market"]["days"][-20:], symbol=sym
        )
    news = research(layout, data, sym, item["context"], detail)["news"]
    model = agent.replay(layout, news, event_research.background(data, sym), item["eventReceipt"])
    return item, model, news


def eligible(layout: LakeLayout, signal: Row | None, opening: str, at: datetime) -> dict[str, str]:
    if not signal:
        return {}
    return validation_events.candidates(opinions.history(layout), signal, opening, at)


def evidence(
    layout: LakeLayout, signal: Row | None, opening: str, cut: datetime, refs: Row, seen: set[str]
) -> Row:
    if not signal:
        if refs:
            raise ValueError("news without a prior registration")
        return {}
    selected = {}
    for sym, stock in signal["stocks"].items():
        if sym not in refs:
            status = "MISSING" if stock["headlineCount"] else "NO_HEADLINES"
            selected[sym] = dict(status=status, direction=None, pause=False)
            continue
        item, model, news = _verified(layout, refs[sym])
        if validation_events.candidates([item], signal, opening, cut) != {sym: refs[sym]}:
            raise ValueError("late or unrelated model output")
        selected[sym] = validation_events.evaluate(signal, item, model, news["items"], seen)
    if not refs.keys() <= selected.keys():
        raise ValueError("out of cohort model evidence")
    return selected


def _outcomes(symbol: str, observed: str, panel: Panel) -> list[Row]:
    """Descriptive, close-to-close. Same conservative clock as the V1.5 paired study."""
    stamp = datetime.fromisoformat(observed).astimezone(ZONE).date().isoformat()
    sessions = [d for d in panel.days if d > stamp]
    result = []
    for h in HORIZONS:
        status = "PENDING"
        detail: dict[str, Any] = {}
        if stamp < panel.days[0]:
            status = "OUTSIDE_WINDOW"
        elif len(sessions) > h:
            price = event_comparison._forward(symbol, sessions[: h + 1], panel.prices)
            status = "OBSERVED" if price is not None else "INCOMPLETE"
            detail = dict(
                start=sessions[0], end=sessions[h], change=price, availableAt=panel.observed
            )
        result.append(dict(sessions=h, status=status, **detail))
    return result


def examples(layout: LakeLayout, panel: Panel, digest: str) -> list[Row]:
    """Retain a single case per first opinion. Never turn an unpaired example into excess return."""
    report = read_report(layout.reports, audit.GROUP, digest)
    if report["panel"] != panel.digest:
        raise ValueError("event panel differs")
    pinned = []
    for sha in report["opinions"]:
        item = read_report(layout.reports, opinions.GROUP, sha)
        if item["eventReceipt"]:
            pinned.append({**item, "sha": sha})
    cases = []
    archive = []
    for f in (layout.reports / headlines.GROUP).glob("*.json"):
        t = read_report(layout.reports, headlines.GROUP, f.stem)
        if not t["error"] and datetime.fromisoformat(t["completed"]) <= datetime.fromisoformat(
            report["asOf"]
        ):
            archive.append({**t, "sha": f.stem})
    seen, used = set(), set()
    for row in sorted(pinned, key=lambda r: (datetime.fromisoformat(r["observed"]), r["sha"])):
        key = (row["symbol"], row["day"])
        if key in seen or row["eventReceipt"] in used:
            continue
        seen.add(key)
        used.add(row["eventReceipt"])
        if not event_comparison._signal(row):
            continue
        item, model, news = _verified(layout, row["sha"])
        summary = None
        for t in sorted(archive, key=lambda r: (r["completed"], r["sha"])):
            if (
                t["fingerprint"] == item["fingerprint"]
                and t["symbol"] == item["symbol"]
                and datetime.fromisoformat(news["cutoff"])
                <= datetime.fromisoformat(t["started"])
                <= datetime.fromisoformat(t["completed"])
                <= datetime.fromisoformat(item["observed"])
            ):
                saved = headlines.replay_sentiment(layout, news, t["sha"])
                summary = dict(
                    sha=t["sha"], counts=saved["result"]["counts"], completed=t["completed"]
                )
                break
        cases.append(
            dict(
                symbol=item["symbol"],
                opinion=item["sha"],
                receipt=model["sha"],
                model=model["model"],
                day=item["day"],
                observed=item["observed"],
                title=summary,
                events=dict(Counter(item["eventLabels"])),
                outcomes=_outcomes(item["symbol"], item["observed"], panel),
            )
        )
    return cases


def paired_history(audits: list[Row]) -> Row:
    """Keep the first closed date's matched set, then retain each earliest observed outcome.

    A still-open signal date may acquire more observations. It is visible in the latest
    V1.5 audit but is excluded here until an official later close. No pair can replace a
    frozen pair for the same date, and matured observations outlive the rolling panel.
    """
    from statistics import fmean

    closed_through = ""
    fixed: dict[tuple[str, str], Row] = {}
    for audit_row in audits:
        through = audit_row["lastSession"]
        if through <= closed_through:
            raise ValueError("unordered paired audit sessions")
        for p in audit_row.get("pairs", []):
            if p["date"] >= through:
                continue
            key = (p["higher"]["opinion"], p["lower"]["opinion"])
            if key not in fixed:
                if p["date"] < closed_through:
                    continue
                fixed[key] = dict(
                    date=p["date"],
                    higher=key[0],
                    lower=key[1],
                    firstAudit=audit_row["asOf"],
                    outcomes={},
                )
            item = fixed[key]
            if item["date"] != p["date"]:
                raise ValueError("matched signal date changed")
            for h in HORIZONS:
                index = str(h)
                value = p["outcomes"][index]
                previous = item["outcomes"].get(index, {})
                if previous.get("status") == "OBSERVED" or (
                    previous.get("status") == "INCOMPLETE" and value["status"] == "OUTSIDE_WINDOW"
                ):
                    continue
                item["outcomes"][index] = value
        closed_through = through
    horizons = []
    for h in HORIZONS:
        by_date: dict[str, list[float]] = {}
        counts: Counter[str] = Counter()
        for record in fixed.values():
            outcome = record["outcomes"][str(h)]
            counts[outcome["status"]] += 1
            if outcome["status"] == "OBSERVED":
                by_date.setdefault(record["date"], []).append(outcome["differenceBps"])
        horizons.append(
            dict(
                sessions=h,
                matched=len(fixed),
                observed=counts["OBSERVED"],
                pending=counts["PENDING"],
                incomplete=counts["INCOMPLETE"],
                outsideWindow=counts["OUTSIDE_WINDOW"],
                signalDates=len(by_date),
                meanDailyDifferenceBps=fmean(fmean(v) for v in by_date.values())
                if by_date
                else None,
            )
        )
    return dict(through=closed_through, pairs=list(fixed.values()), horizons=horizons)
