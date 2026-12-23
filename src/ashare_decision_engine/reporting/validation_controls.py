"""Track a preselected comparison slate through the existing immutable event-pair audit."""

from __future__ import annotations

from datetime import datetime

from ashare_decision_engine.orchestration import validation_peers
from ashare_decision_engine.reporting import diagnosis_opinions
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.storage.layout import LakeLayout


def _first(history: list[Row], at: datetime) -> dict[tuple[str, str], Row]:
    """The first structured result per company/close wins even if it is later rejected."""
    records: dict[tuple[str, str], Row] = {}
    for r in sorted(history, key=lambda x: (datetime.fromisoformat(x["observed"]), x["sha"])):
        if r["eventReceipt"] and datetime.fromisoformat(r["observed"]) <= at:
            records.setdefault((r["symbol"], r["day"]), r)
    return records


def _status(
    record: Row, first: dict[tuple[str, str], Row], checked: set[frozenset[str]], now: datetime
) -> Row:
    start = datetime.fromisoformat(record["asOf"])
    end = datetime.fromisoformat(record["until"])
    rows = []
    matched_ids: set[str] = set()
    for check in record["checks"]:
        ids = []
        stamps: Row = {}
        prior = False
        for leg in ("anchor", "peer"):
            r = first.get((check[leg]["symbol"], record["day"]))
            if not r:
                continue
            stamp = datetime.fromisoformat(r["observed"])
            if stamp < start or r["panel"] != record["panel"]:
                prior = True
            elif stamp < end:
                ids.append(r["sha"])
                stamps[leg] = r["observed"]
        admitted = check["status"] == "COMPARABLE"
        accepted = admitted and not prior and len(set(ids)) == 2 and frozenset(ids) in checked
        if accepted:
            if matched_ids.intersection(ids):
                raise ValueError("reused peer opinion")
            matched_ids.update(ids)
        rows.append(dict(**check, submitted=len(ids), stamps=stamps, prior=prior, matched=accepted))
    valid = [x for x in rows if x["status"] == "COMPARABLE"]
    return dict(
        day=record["day"],
        sha=record["sha"],
        asOf=record["asOf"],
        until=record["until"],
        plans=record["plans"],
        checks=rows,
        open=start <= now < end,
        candidates=sum(p["eligible"] for p in record["plans"]),
        reviewed=len(rows),
        comparable=len(valid),
        independentCap=len({r["anchor"]["symbol"] for r in valid}),
        submitted=sum(x["submitted"] == 2 and not x["prior"] for x in valid),
        matched=sum(x["matched"] for x in valid),
    )


def track(layout: LakeLayout, items: list[Row], audit: Row, at: datetime, *, verify: bool) -> Row:
    """Only the independent, locked pair audit can confer matched status. Never count leads."""
    signals = [e for e in items if e["kind"] == "SIGNAL"]
    observed = {e["data"]["from"]: e["data"]["sessions"][0] for e in items if e["kind"] == "CLOSE"}
    checked = {frozenset((p["higher"], p["lower"])) for p in audit["pairs"]}
    first = None
    latest = None
    days = []
    for item in signals:
        record = validation_peers.load(layout, item, verify=verify)
        day = item["data"]["day"]
        latest = None
        if record and datetime.fromisoformat(record["asOf"]) <= at:
            if first is None:
                first = _first(diagnosis_opinions.history(layout), at)
            latest = _status(record, first, checked, at)
        if day in observed:
            count = {
                k: latest[k] if latest else None
                for k in (
                    "sha",
                    "candidates",
                    "reviewed",
                    "comparable",
                    "independentCap",
                    "submitted",
                    "matched",
                )
            }
            days.append(dict(day=observed[day], signal=day, **count))
    return dict(latest=latest, days=days)
