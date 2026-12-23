"""Bind an independent research opinion to the stock, exact public inputs and event receipt."""

from __future__ import annotations

from datetime import UTC, datetime

from ashare_decision_engine.features import agent_diagnosis, event_research
from ashare_decision_engine.features.entry_conditions import PERMISSIONS
from ashare_decision_engine.orchestration import (
    diagnosis_agent,
    diagnosis_documents,
    diagnosis_funding,
)
from ashare_decision_engine.reporting.diagnosis_evidence import Row, read_report, save_receipt
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes

GROUP = "diagnosis-opinions"


def _judgment(
    stock: Row, center: Row, report: Row, agent: Row | None, documents: Row | None
) -> Row:
    symbol = stock["id"]
    return agent_diagnosis.opinion(
        stock,
        center["rows"][symbol],
        center["market"],
        report,
        center.get("quarterly", {}).get("rows", {}).get(symbol),
        agent,
        center.get("funding", {}).get("rows", {}).get(symbol),
        documents,
    )


def attach_agents(layout: LakeLayout, data: Row, digests: list[str]) -> Row:
    """Only rehydrate paid evidence when explicitly pinned. This build step never calls an API."""
    if data["sample"] and digests:
        raise ValueError("no language analysis for samples")
    center = data["center"]
    if not digests and "quarterly" not in center and not center.get("documents"):
        return data
    agents: Row = {}
    for sha in digests:
        symbol = read_report(layout.reports, diagnosis_agent.GROUP, sha)["symbol"]
        if symbol in agents or symbol not in center.get("research", {}):
            raise ValueError("missing or duplicate analysis scope")
        news = center["research"][symbol]["news"]
        facts = event_research.background(data, symbol)
        agent = diagnosis_agent.replay(layout, news, facts, sha)
        agents[symbol] = {**agent, "facts": facts}
    center["agents"] = agents
    local = {}
    for code, context in center.get("research", {}).items():
        if code not in agents and "sentiment" in context:
            local[code] = event_research.local_review(
                context["news"], context["sentiment"], event_research.background(data, code)
            )
    center["checklists"] = local
    center["opinions"] = {
        stock["id"]: _judgment(
            stock,
            center,
            center["reports"][stock["id"]],
            agents.get(stock["id"]) or local.get(stock["id"]),
            center.get("documents", {}).get(stock["id"]),
        )
        for stock in data["stocks"]
    }
    return data


def _opinion(
    layout: LakeLayout,
    data: Row,
    *,
    bundle: str,
    symbol: str,
    detail: Row | None,
    context: Row | None,
    model: Row | None,
    observed: str,
    documents: Row | None,
) -> Row:
    from ashare_decision_engine.reporting.diagnosis_center import inspect_stock

    if data["sample"] or symbol not in data["center"]["rows"]:
        raise ValueError("a real security is required")
    center = data["center"]
    stock = next(s for s in data["stocks"] if s["id"] == symbol)
    pinned = center["details"].get(symbol)
    if (detail or {}).get("sha") == (pinned or {}).get("sha"):
        report = center["reports"][symbol]
    else:
        report = inspect_stock(data, stock, detail)
        if "funding" in center:
            # A later stock detail can carry different official exchange observations.
            # Rebuild this row from the same five raw vendor days against that exact detail.
            latest = diagnosis_funding.load(
                layout.reports,
                center["funding"]["sha"],
                center["market"]["days"],
                {symbol: center["rows"][symbol]},
                {symbol: detail},
            )
            center = {**center, "funding": latest}
    confirmation: Row = {}
    if data.get("workbench", {}).get("confirmTurnover"):
        from ashare_decision_engine.features import diagnosis_confirmation

        projected, log = diagnosis_confirmation.complete(center, symbol, detail, context)
        if window := data["workbench"].get("orders", {}).get(symbol):
            from ashare_decision_engine.orchestration import diagnosis_orders

            projected, status = diagnosis_orders.apply(center, symbol, projected, window)
            log["orders"] = status
        if log["added"] or log.get("orders", {}).get("status") == "CONFIRMED":
            report = inspect_stock(data, stock, projected)
        if log.get("orders", {}).get("status") == "DISPUTED":
            report = {
                **report,
                "gaps": report["gaps"] + ["五日大单金额或收盘价与其他记录不一致"],
                "state": report["state"]
                if report["state"] in {"SPECIAL", "VETO"}
                else "UNVERIFIED",
            }
        confirmation = dict(confirmation=log, confirmedReport=report)
    clocks = [center["observed"]]
    if sample := confirmation.get("confirmation", {}).get("orders"):
        clocks.append(sample["observed"])
    if curve := data.get("workbench", {}).get("curve"):
        clocks.append(curve["observed"])
        confirmation["yieldCheck"] = curve["sha"]
        if status := data["workbench"].get("continuity"):
            if status["current"] != bundle:
                raise ValueError("wrong yield history for opinion")
            confirmation["yieldHistory"] = status["sha"]
            clocks.append(status["finished"])
        if curve["conflicts"]:
            report = {
                **report,
                "gaps": report["gaps"] + ["中债和辅助来源的十年期收益率不一致"],
                "state": report["state"]
                if report["state"] in {"SPECIAL", "VETO"}
                else "UNVERIFIED",
            }
            confirmation["confirmedReport"] = report
    if detail:
        clocks.append(detail["decision_time"])
    if context:
        if context["symbol"] != symbol or context["day"] != center["market"]["day"]:
            raise ValueError("mixed context")
        clocks.append(context["observed"])
    if model:
        if not context or model["fingerprint"] != context["news"]["fingerprint"]:
            raise ValueError("mismatched event scope")
        clocks.append(model["completed"])
    if documents:
        if (
            not context
            or documents["symbol"] != symbol
            or documents["fingerprint"] != context["news"]["fingerprint"]
            or documents.get("indexDetail") not in (None, (detail or {}).get("sha"))
        ):
            raise ValueError("mismatched document scope")
        clocks.append(documents["observed"])
    when = datetime.fromisoformat(observed)
    if not max(map(datetime.fromisoformat, clocks)) <= when <= datetime.now(UTC):
        raise ValueError("opinion predates its evidence")
    local = center.get("checklists", {}).get(symbol)
    if not context or not local or local["fingerprint"] != context["news"]["fingerprint"] or model:
        local = None
    if local and datetime.fromisoformat(local["completed"]) > when:
        raise ValueError("later sentiment receipt")
    result = _judgment(stock, center, report, model or local, documents)
    extra: Row = dict(confirmation)
    if "workbench" in data:
        from ashare_decision_engine.reporting.diagnosis_dossier import derive

        extra["dossier"] = derive(
            layout.reports,
            stock,
            context,
            documents,
            model,
            result,
            data["workbench"].get("enterprise"),
            observed,
        )
    return dict(
        **extra,
        version=agent_diagnosis.VERSION,
        symbol=symbol,
        day=center["market"]["day"],
        month=data["date"],
        observed=observed,
        bundle=bundle,
        panel=center["panel"],
        quarterly=center.get("quarterly", {}).get("sha"),
        funding=center.get("funding", {}).get("sha"),
        fundingReview=center.get("funding", {}).get("rows", {}).get(symbol),
        detail=detail["sha"] if detail else None,
        context=context["sha"] if context else None,
        fingerprint=context["news"]["fingerprint"] if context else None,
        documents=documents["sha"] if documents else None,
        eventReceipt=model["sha"] if model else None,
        localReceipt=local["sha"] if local else None,
        eventLabels=[g["label"] for g in model["groups"]] if model else [],
        comparison=dict(
            industry=stock["industry"],
            value=report["value"]["score"],
            timing=report["timing"]["low"],
        ),
        quant=sha256_bytes(canonical_json_bytes(report)),
        result=result,
        **PERMISSIONS,
    )


def save(
    layout: LakeLayout,
    data: Row,
    bundle: str,
    symbol: str,
    *,
    detail: Row | None,
    context: Row | None,
    model: Row | None,
    documents: Row | None = None,
) -> Row:
    if not documents and context:
        doc = data["center"].get("documents", {}).get(symbol)
        if (
            doc
            and doc["fingerprint"] == context["news"]["fingerprint"]
            and doc.get("indexDetail") in (None, (detail or {}).get("sha"))
        ):
            documents = doc
    record = _opinion(
        layout,
        data,
        bundle=bundle,
        symbol=symbol,
        detail=detail,
        context=context,
        model=model,
        observed=datetime.now(UTC).isoformat(),
        documents=documents,
    )
    return {**record, "sha": save_receipt(layout.reports, GROUP, record).stem}


def replay(layout: LakeLayout, digest: str, *, base: Row | None = None) -> Row:
    item: Row = replay_evidence(layout, digest, base=base)["item"]
    return item


def replay_evidence(layout: LakeLayout, digest: str, *, base: Row | None = None) -> Row:
    """Keep the precise public inputs used for the judgment, without a second chart rebuild."""
    from ashare_decision_engine.orchestration.diagnosis_detail import load_detail
    from ashare_decision_engine.reporting.diagnosis_center import restore
    from ashare_decision_engine.reporting.diagnosis_research import research

    obj = read_report(layout.reports, GROUP, digest)
    data = restore(layout, obj["bundle"], replay=True) if base is None else base
    center = data["center"]
    symbol = obj["symbol"]
    detail = center["details"].get(symbol)
    if obj["detail"] != (detail or {}).get("sha"):
        detail = load_detail(
            layout, obj["detail"], days=center["market"]["days"][-20:], symbol=symbol
        )
    context = research(layout, data, symbol, obj["context"], detail) if obj["context"] else None
    agent = None
    facts = None
    if obj["eventReceipt"]:
        if context is None:
            raise ValueError("events require their original headlines")
        facts = event_research.background(data, symbol)
        agent = diagnosis_agent.replay(layout, context["news"], facts, obj["eventReceipt"])
    documents = None
    if obj["documents"]:
        if context is None:
            raise ValueError("documents require their original context")
        documents = diagnosis_documents.load(
            layout.reports,
            obj["documents"],
            context["news"],
            center.get("quarterly", {}).get("rows", {}).get(symbol),
            detail=detail,
        )
    from ashare_decision_engine.reporting.diagnosis_dossier import bind_for_replay

    actual = _opinion(
        layout,
        bind_for_replay(layout.reports, data, obj),
        bundle=obj["bundle"],
        symbol=symbol,
        detail=detail,
        context=context,
        model=agent,
        observed=obj["observed"],
        documents=documents,
    )
    if sha256_bytes(canonical_json_bytes(actual)) != digest:
        raise ValueError("opinion replay mismatch")
    return dict(
        item={**actual, "sha": digest},
        facts=facts,
        news=context["news"] if agent and context else None,
    )


def history(layout: LakeLayout, symbol: str | None = None) -> list[Row]:
    rows = []
    for path in (layout.reports / GROUP).glob("*.json"):
        obj = read_report(layout.reports, GROUP, path.stem)
        if obj["version"] != agent_diagnosis.VERSION or any(
            obj.get(k) is not False for k in PERMISSIONS
        ):
            raise ValueError("unexpected opinion authority")
        if symbol is None or symbol == obj["symbol"]:
            rows.append({**obj, "sha": path.stem})
    return sorted(rows, key=lambda row: (row["observed"], row["sha"]), reverse=True)
