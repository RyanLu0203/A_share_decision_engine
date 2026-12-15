"""Explicitly fill missing public evidence for the dated research lists. Never call a model."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import TYPE_CHECKING

from ashare_decision_engine.features.diagnosis_focus import monthly, priority
from ashare_decision_engine.orchestration.diagnosis_context import collect_context
from ashare_decision_engine.orchestration.diagnosis_detail import detail_events
from ashare_decision_engine.orchestration.diagnosis_market import last_cutoff
from ashare_decision_engine.reporting.diagnosis_center import build_center, compose, inputs, summary
from ashare_decision_engine.reporting.diagnosis_evidence import Row

if TYPE_CHECKING:
    from ashare_decision_engine.storage.layout import LakeLayout


def shortlist(
    layout: LakeLayout, data: Row, *, count: int, monthly_charts: bool, network: bool
) -> Iterator[Row]:
    if data["sample"] or count < 0:
        raise ValueError("explicit public stock scope required")
    center = data["center"]
    daily = priority(data)[:count]
    extra = [r["symbol"] for r in monthly(data["stocks"])] if monthly_charts else []
    stored = center.get("research", {})
    charts = [k for k in dict.fromkeys([*daily, *center["details"], *extra]) if k not in stored]
    yield dict(
        stage="PLAN", day=center["market"]["day"], details=daily, charts=charts, network=network
    )
    if not network:
        return
    cutoff = date.fromisoformat(center["through"])
    params = inputs(data)
    checks = set(daily)
    contexts = set(charts)
    for symbol in dict.fromkeys([*daily, *charts]):
        if last_cutoff(datetime.now(UTC)) > cutoff:
            yield dict(stage="EXPIRED", day=center["market"]["day"])
            break
        if symbol in checks:
            for event in detail_events(layout, symbol, center["market"]["days"]):
                if event["stage"] == "FINAL":
                    detail = event["detail"]
                    params["reviews"].append(detail["sha"])
                    # Adding filings changes the reviewed title set. Never relabel old text automatically.
                    old = stored.get(symbol, {}).get("sentiment")
                    if old:
                        params["sentiments"].remove(old["sha"])
                    agent = center.get("agents", {}).get(symbol)
                    if agent:
                        params["agents"].remove(agent["sha"])
                    if symbol in center.get("documents", {}):
                        params["documents"].remove(center["documents"][symbol]["sha"])
                    yield dict(
                        stage="REVIEW", symbol=symbol, sha=detail["sha"], status=detail["status"]
                    )
                else:
                    yield {**event, "symbol": symbol}
        if symbol in contexts:
            for event in collect_context(layout, data, symbol):
                if event["stage"] == "FINAL":
                    params.setdefault("contexts", []).append(event["receipt"])
                    yield {**event, "stage": "CONTEXT"}
                else:
                    yield event
    refreshed = compose(layout, **params)
    html, receipt = build_center(layout, refreshed)
    info = summary(refreshed)
    yield dict(
        stage="FINAL",
        day=info["day"],
        ready=info["ready"],
        stateCounts=info["stateCounts"],
        bundle=receipt.stem,
        receipt=str(receipt),
        html=str(html),
        actionable=False,
    )
