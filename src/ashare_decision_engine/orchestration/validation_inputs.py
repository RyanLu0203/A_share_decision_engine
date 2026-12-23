"""Prepare and re-derive an ex-ante C/R6 observation from the real public workbench."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta

from ashare_decision_engine.backtest import validation_plan as rules
from ashare_decision_engine.backtest.validation_regime import resolve
from ashare_decision_engine.data.quote_review import check_eod
from ashare_decision_engine.features import validation_adjustments, validation_technical
from ashare_decision_engine.orchestration import (
    diagnosis_daily,
    diagnosis_orders,
    diagnosis_workspace,
    validation_index,
    validation_quotes,
)
from ashare_decision_engine.orchestration.diagnosis_market import Panel, load_panel
from ashare_decision_engine.reporting import diagnosis_center, diagnosis_opinions
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report
from ashare_decision_engine.storage.layout import LakeLayout


def period(data: Row, prior: Row | None) -> tuple[list[Row], bool]:
    end = data["center"]["market"]["day"]
    age = (date.fromisoformat(end) - date.fromisoformat(data["date"])).days
    if not 0 <= age <= rules.PROTOCOL["maxAge"]:
        raise ValueError("a fresh monthly public archive is required")
    if prior:
        if data["date"] < prior["formation"] or end <= prior["day"]:
            raise ValueError("stale decision inputs")
        if data["date"] == prior["formation"]:
            if data["refs"]["monthly-quality"] != prior["quality"]:
                raise ValueError("monthly C formation revised")
            return prior["roster"], False
    return rules.roster(data["stocks"]), True


def _index(layout: LakeLayout, panel: Panel, emit: Callable[[Row], None]) -> str:
    root = layout.reports
    ready = []
    for f in (root / validation_index.GROUP).glob("*.json"):
        item = read_report(root, validation_index.GROUP, f.stem)
        if item["day"] == panel.day:
            try:
                validation_index.validate(item, panel, datetime.now(UTC))
            except ValueError:
                continue
            ready.append((item["observed"], f.stem))
    return (
        min(ready)[1]
        if ready
        else validation_index.capture(root, date.fromisoformat(panel.day), emit)
    )


def acquire(layout: LakeLayout, data: Row, prior: Row | None, emit: Callable[[Row], None]) -> Row:
    """Only the public update path calls this. No submission to any language model."""
    root = layout.reports
    panel = load_panel(root, data["center"]["panel"])
    plan, _ = period(data, prior)
    codes = rules.codes(plan)
    index = _index(layout, panel, emit)
    emit(dict(stage="VALIDATION_INDEX", day=panel.day, receipt=index))
    extra = diagnosis_daily._enrich(layout, data, 0, None, emit, repeat=codes)
    c = extra["center"]
    inputs = diagnosis_center.inputs(extra)
    inputs["documents"] = sorted(diagnosis_workspace._documents(root, c, True, emit).values())
    orders = diagnosis_orders.resolve(root, c, True, emit)
    quotes = validation_quotes.capture(root, panel, codes, [panel.day], emit)
    return dict(
        workspace=data["workbench"]["sha"], inputs=inputs, orders=orders, quotes=quotes, index=index
    )


def _stocks(layout: LakeLayout, base: Row, refs: Row, panel: Panel, at: datetime) -> Row:
    args = refs["inputs"]
    original = diagnosis_center.inputs(base)
    supplements = {"reviews", "contexts", "documents"}
    if {k: v for k, v in original.items() if k not in supplements} != {
        k: v for k, v in args.items() if k not in supplements
    } or any(not set(original.get(k, [])) <= set(args.get(k, [])) for k in ("reviews", "contexts")):
        raise ValueError("changed monthly, macro or daily inputs")
    extra = diagnosis_center.compose(layout, **args)
    orders = {
        sym: diagnosis_orders.load(layout.reports, sym, panel.days[-5:], key)
        for sym, key in refs["orders"].items()
    }
    if any(datetime.fromisoformat(r["observed"]) > at for r in orders.values()):
        raise ValueError("later order flow")
    return {**extra, "workbench": {**base["workbench"], "orders": orders}}


def _read(layout: LakeLayout, data: Row, symbol: str, bar: Row, at: datetime) -> Row:
    c = data["center"]
    context = c.get("research", {}).get(symbol)
    detail = c["details"].get(symbol)
    if not context or not detail:
        raise ValueError("missing individual market evidence")
    item = diagnosis_opinions._opinion(
        layout,
        data,
        bundle=data["workbench"]["bundle"],
        symbol=symbol,
        detail=detail,
        context=context,
        model=None,
        observed=at.isoformat(),
        documents=c["documents"].get(symbol),
    )
    days = c["market"]["days"]
    t = rules.technical(context.get("prices", {}), context.get("zones", {}), days[-1], days[-2])
    if t["available"]:
        candles = context.get("candles")
        if not isinstance(candles, dict) or not isinstance(candles.get("day"), dict):
            raise ValueError(validation_adjustments.ERROR)
        validation_adjustments.verify(candles["day"], context["prices"])
        validation_technical.verify(context["prices"], context["zones"], days, bar["close"])
    result = item["result"]
    if result["newsWeight"] != 0 or result["state"] not in {
        "WAIT",
        "WATCH",
        "PAPER",
        "VETO",
        "UNVERIFIED",
    }:
        raise ValueError("non-quantitative risk decision")
    counts = len(context["news"]["items"])
    return dict(
        state=result["state"],
        veto=result["veto"],
        gaps=result["gaps"],
        waiting=result["waiting"],
        eligible=result["state"] in ("WAIT", "WATCH", "PAPER")
        and bar["ordinary"]
        and bool(bar["meanAmount"])
        and t["available"],
        technical=t,
        close=bar["close"],
        meanAmount=bar["meanAmount"],
        headlineCount=counts,
        context=context["sha"],
        detail=detail["sha"],
        quant=item["quant"],
        fingerprint=context["news"]["fingerprint"],
        value=item["comparison"]["value"],
        timing=item["comparison"]["timing"],
    )


def derive(layout: LakeLayout, base: Row, refs: Row, prior: Row | None, at: datetime) -> Row:
    """Read all inputs at an explicit clock, independently of when a return becomes available."""
    panel = load_panel(layout.reports, base["center"]["panel"])
    check_eod(date.fromisoformat(panel.day), at)
    w = base["workbench"]
    if (
        base["sample"]
        or refs["workspace"] != w["sha"]
        or not w["fresh"]
        or not datetime.fromisoformat(w["asOf"]) <= at <= datetime.now(UTC)
    ):
        raise ValueError("stale or mixed public panel")
    index = validation_index.load(layout.reports, refs["index"], panel, at)
    next_day = (
        index["nextSession"] or (date.fromisoformat(panel.day) + timedelta(days=1)).isoformat()
    )
    if not at < rules.deadline(next_day):
        raise ValueError("decision window already closed")
    plan, reset = period(base, prior)
    same = prior if prior and prior["day"] == panel.days[-2] else None
    r6 = resolve(index["levels"], panel.days, panel.prices, prior=same["r6"] if same else None)
    data = _stocks(layout, base, refs, panel, at)
    bars, citations = validation_quotes.read(layout.reports, panel, refs["quotes"], [panel.day], at)
    codes = rules.codes(plan)
    if sorted(codes) != sorted(bars[panel.day]):
        raise ValueError("signal quotes differ from C roster")
    stocks = {sym: _read(layout, data, sym, bars[panel.day][sym], at) for sym in codes}
    if codes and all(s["state"] == "UNVERIFIED" for s in stocks.values()):
        raise ValueError("common evidence incomplete")
    return dict(
        day=panel.day,
        asOf=at.isoformat(),
        formation=data["date"],
        quality=data["refs"]["monthly-quality"],
        panel=panel.digest,
        newsSince=panel.days[-rules.EVENT_SESSIONS],
        roster=plan,
        reset=reset,
        stocks=stocks,
        r6=r6,
        nextSession=index["nextSession"],
        indexSources=index["sources"],
        priceSources=citations,
        newsAudit=w["newsAudit"]["sha"],
        marketScore=data["center"]["market"]["score"],
        universe=len(data["stocks"]),
    )


def register(layout: LakeLayout, seed: str, items: list[Row], base: Row, refs: Row) -> Row:
    """Seal once. A recheck that improves the workbench cannot rewrite an earlier registration."""
    from ashare_decision_engine.reporting import validation_journal as journal

    if base["workbench"]["seed"] != seed:
        raise ValueError("unexpected public trial lineage")
    payload = derive(layout, base, refs, journal.previous_signal(items), datetime.now(UTC))
    return journal.append(layout.reports, seed, items, "SIGNAL", refs, payload)
