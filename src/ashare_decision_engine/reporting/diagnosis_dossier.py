"""Derive V2 dossier fields only from bound title, issuer and financial receipts."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from ashare_decision_engine.features import research_dossier
from ashare_decision_engine.orchestration import diagnosis_documents, diagnosis_enterprise
from ashare_decision_engine.reporting.diagnosis_evidence import Row, verified


def proofs(reports: Path, context: Row | None, documents: Row | None) -> dict[int, Row]:
    from ashare_decision_engine.storage.event_text import pdf_pages

    if not context or not documents:
        return {}
    news = context["news"]
    if news["fingerprint"] != documents["fingerprint"] or news["symbol"] != documents["symbol"]:
        raise ValueError("issuer evidence changed")
    items = {r["id"]: r for r in news["items"]}
    records = {}
    for item in documents["sources"]:
        if item["error"] or not item["job"].isdigit():
            continue
        idx = int(item["job"])
        article = items[idx]
        if (
            article["kind"] != "notice"
            or article["source"] != "cninfo"
            or article["url"] != item["url"]
            or article["time"] != item["day"]
            or "".join(article["title"].split()) != "".join(item["title"].split())
            or idx in records
        ):
            raise ValueError("unverified company notice link")
        sha = item["sha"]
        body = verified(reports / diagnosis_documents.PDF / (sha + ".pdf"), sha)
        pages = pdf_pages(body)
        records[idx] = dict(
            reference=idx,
            sha=sha,
            day=item["day"],
            title=item["title"],
            url=item["url"],
            pages=len(pages),
            award=research_dossier.bid(pages, item["title"]),
        )
    return records


def derive(
    reports: Path,
    stock: Row,
    context: Row | None,
    documents: Row | None,
    model: Row | None,
    result: Row,
    enterprise: Row | None,
    observed: str,
) -> Row:
    value = None
    if enterprise:
        if datetime.fromisoformat(enterprise["observed"]) > datetime.fromisoformat(observed):
            raise ValueError("later fundamentals in a research opinion")
        value = enterprise["rows"][stock["id"]]
    verified_notices = proofs(reports, context, documents)
    day = (context or {}).get("day", observed[:10])
    research = research_dossier.dossier(result, stock, context, model, verified_notices, value, day)
    research["enterprise"] = enterprise["sha"] if enterprise else None
    research["unverifiedDocuments"] = [
        a["job"] for a in (documents or {}).get("sources", []) if a["error"]
    ]
    return research


def bind_for_replay(reports: Path, data: Row, record: Row) -> Row:
    """V1.5 opinions have no secondary financial input, regardless of today's available history."""
    if "dossier" not in record:
        return {k: v for k, v in data.items() if k != "workbench"}
    from ashare_decision_engine.orchestration import diagnosis_yield_check as yields

    status = None
    if key := record.get("yieldHistory"):
        from ashare_decision_engine.orchestration import diagnosis_continuity as continuity
        from ashare_decision_engine.orchestration import diagnosis_rate_history as rates
        from ashare_decision_engine.reporting.diagnosis_evidence import read_report

        status = {**read_report(reports, continuity.GROUP, key), "sha": key}
        if status["current"] != record["bundle"] or status["day"] != record["day"]:
            raise ValueError("yield history is bound to a different close")
        rates.verify_checks(
            reports,
            status["sessions"],
            status["until"],
            status["rateChecks"],
            datetime.fromisoformat(status["finished"]),
        )
    curve = (
        yields.load(reports, data["center"]["market"], status, record["yieldCheck"])
        if record.get("yieldCheck")
        else None
    )
    windows = {}
    if check := record.get("confirmation", {}).get("orders"):
        from ashare_decision_engine.orchestration import diagnosis_orders

        symbol = record["symbol"]
        windows[symbol] = diagnosis_orders.load(
            reports, symbol, data["center"]["market"]["days"][-5:], check["sha"]
        )
    sha = record["dossier"]["enterprise"]
    enterprise = diagnosis_enterprise.load(reports, data, sha) if sha else None
    return {
        **data,
        "workbench": {
            "enterprise": enterprise,
            "confirmTurnover": "confirmation" in record,
            "curve": curve,
            "orders": windows,
            "continuity": status,
        },
    }
