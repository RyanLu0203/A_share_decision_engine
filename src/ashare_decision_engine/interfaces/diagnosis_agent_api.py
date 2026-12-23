"""Loopback research review. Never forward text or numeric evidence from the browser."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from threading import Lock

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response

from ashare_decision_engine.features.event_research import background, public_input
from ashare_decision_engine.orchestration import diagnosis_agent as agent
from ashare_decision_engine.orchestration import diagnosis_documents
from ashare_decision_engine.reporting import diagnosis_opinions as opinions
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.manifest import sha256_bytes


def register(
    app: FastAPI,
    layout: LakeLayout,
    repo: Path | None,
    data: Row,
    bundle: str,
    *,
    headers: dict[str, str],
    authorize: Callable[[str, Request], None],
    snapshot: Callable[[str], tuple[Row | None, Row | None]],
    lock: Lock,
) -> None:
    checked: dict[tuple[str, str, str | None], Row] = {
        (sym, row["fingerprint"], data["center"]["details"].get(sym, {}).get("sha")): row
        for sym, row in data["center"].get("documents", {}).items()
    }

    def reply(content: Row) -> Response:
        return Response(
            content=canonical_json_bytes(content), media_type="application/json", headers=headers
        )

    @app.post("/local/agent/{symbol}")
    def research_agent(symbol: str, request: Request) -> Response:
        authorize(symbol, request)
        h = request.headers
        mode = h.get("x-mode")
        if mode not in {"save", "history", "preview", "paid", "documents"}:
            raise HTTPException(400, "unknown research mode")
        paid = mode == "paid"
        if paid and h.get("x-consent") != "paid-public-research-v1":
            raise HTTPException(403, "explicit public data transmission and payment required")
        exclusive = paid or mode == "documents"
        if exclusive and not lock.acquire(blocking=False):
            raise HTTPException(429, "analysis in progress")
        try:
            if mode == "history":
                return reply({"symbol": symbol, "history": opinions.history(layout, symbol)[:30]})
            detail, context = snapshot(symbol)
            news = context["news"] if context else None
            if (
                h.get("x-detail", "") != (detail["sha"] if detail else "")
                or h.get("x-context", "") != (context["sha"] if context else "")
                or h.get("x-titles", "") != (news["fingerprint"] if news else "")
            ):
                raise HTTPException(409, "evidence changed")
            if (paid or mode == "preview") and (not news or not news["items"]):
                raise HTTPException(409, "missing headlines")
            key = (symbol, news["fingerprint"], detail["sha"] if detail else None) if news else None
            documents = checked.get(key) if key else None
            if mode == "documents":
                if not news or key is None:
                    raise HTTPException(409, "refresh public news first")
                quarter = data["center"].get("quarterly", {}).get("rows", {}).get(symbol)
                jobs = diagnosis_documents._plan(symbol, news, quarter, detail)
                if (
                    not documents
                    or set(jobs) != {s["job"] for s in documents["sources"]}
                    or any(item["error"] for item in documents["sources"])
                ):
                    sha = diagnosis_documents.collect(layout.reports, news, quarter, detail=detail)
                    latest = diagnosis_documents.load(
                        layout.reports, sha, news, quarter, detail=detail
                    )
                    # A partial retry cannot discard a previously verified disclosure.
                    prior = (
                        {s["job"] for s in documents["sources"] if not s["error"]}
                        if documents
                        else set()
                    )
                    if prior <= {s["job"] for s in latest["sources"] if not s["error"]}:
                        checked[key] = documents = latest
            facts = background(data, symbol)
            model = None
            if news and news["items"]:
                if paid or mode == "preview":
                    digest = sha256_bytes(agent.request_body(news, facts))
                    if mode == "preview":
                        return reply(
                            dict(
                                symbol=symbol,
                                request=digest,
                                public=public_input(news, facts),
                                external=False,
                                previous=agent.prior_submission(layout, news, facts),
                            )
                        )
                    if h.get("x-request") != digest:
                        raise HTTPException(409, "review the exact request before sending")
                    model = agent.study(
                        layout,
                        news,
                        facts,
                        repo=repo,
                        allow_paid_call=True,
                        allow_source_transmission=True,
                    )
                else:
                    model = agent.cached(layout, news, facts)
            failure = model if model and model.get("error") else None
            if failure:
                model = None
            document_error = None
            if (
                paid
                and model
                and "workbench" in data
                and not documents
                and news
                and key
                and any(a["kind"] == "notice" for a in news["items"])
            ):
                # Optional local check after model validation. A failed PDF lookup must never
                # cause an extra model request or discard a previously successful response.
                try:
                    quarter = data["center"].get("quarterly", {}).get("rows", {}).get(symbol)
                    sha = diagnosis_documents.collect(layout.reports, news, quarter, detail=detail)
                    documents = diagnosis_documents.load(
                        layout.reports, sha, news, quarter, detail=detail
                    )
                    checked[key] = documents
                except Exception:
                    document_error = "UNAVAILABLE"
            history = opinions.save(
                layout,
                data,
                bundle,
                symbol,
                detail=detail,
                context=context,
                model=model,
                documents=documents,
            )
            return reply(
                dict(
                    symbol=symbol,
                    history=history,
                    documents=documents,
                    model={**model, "facts": facts} if model else None,
                    failure=failure,
                    **({"documentError": document_error} if document_error else {}),
                )
            )
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "research unavailable") from None
        finally:
            if exclusive:
                lock.release()
