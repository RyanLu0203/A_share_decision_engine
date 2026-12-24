"""Opt-in loopback-only stock review. Independent of the P11 read-only API."""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from secrets import compare_digest, token_urlsafe
from threading import Condition, Lock, Thread
from time import monotonic

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from ashare_decision_engine.orchestration.diagnosis_context import collect_context
from ashare_decision_engine.orchestration.diagnosis_detail import detail_events
from ashare_decision_engine.orchestration.diagnosis_market import last_cutoff
from ashare_decision_engine.reporting.diagnosis_center import save_review
from ashare_decision_engine.reporting.diagnosis_demo import render
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.reporting.diagnosis_research import research
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.layout import LakeLayout

CACHE_SECONDS = 900
MAX_ACTIVE = 2
CACHE_ITEMS = 64


def _line(data: Row) -> bytes:
    return canonical_json_bytes(data) + b"\n"


@dataclass
class _Job:
    updates: list[bytes] = field(default_factory=list)
    condition: Condition = field(default_factory=Condition)
    complete: bool = False
    expires: float = 0.0

    def send(self, update: Row) -> None:
        line = _line(update)
        with self.condition:
            self.updates.append(line)
            self.condition.notify_all()

    def stream(self) -> Iterator[bytes]:
        i = 0
        while True:
            with self.condition:
                while i >= len(self.updates) and not self.complete:
                    self.condition.wait()
                if i == len(self.updates):
                    return
                item = self.updates[i]
            yield item
            i += 1


def _remaining(stamp: str) -> float:
    age = (datetime.now(UTC) - datetime.fromisoformat(stamp)).total_seconds()
    return CACHE_SECONDS - age if 0 <= age < CACHE_SECONDS else 0.0


class ReviewCache:
    """Coalesce identical requests. A client disconnect never aborts an audit receipt."""

    failure = "REVIEW_UNAVAILABLE"

    def __init__(self, layout: LakeLayout, bundle: str, data: Row):
        self.layout = layout
        self.bundle = bundle
        self.data = data
        self.jobs: OrderedDict[str, _Job] = OrderedDict()
        self.lock = Lock()

    def latest(self, symbol: str) -> Row | None:
        with self.lock:
            job = self.jobs.get(symbol)
            if not job:
                return None
            with job.condition:
                item = json.loads(job.updates[-1]) if job.updates else {}
            return dict(item) if item.get("stage") == "FINAL" else None

    def _orders(self, symbol: str, detail: Row) -> None:
        """Keep a per-server supplement for a search outside the prepared shortlist."""
        windows = self.data.get("workbench", {}).get("orders")
        if (
            not isinstance(windows, dict)
            or "flow" not in detail
            or len(detail["flow"]) == 5
            or (symbol in windows and not windows[symbol].get("error"))
        ):
            return
        from ashare_decision_engine.orchestration import diagnosis_orders as orders

        days = self.data["center"]["market"]["days"][-5:]
        key = orders.reconcile(self.layout.reports, days, {symbol}, True, lambda _: None)[symbol]
        item = orders.load(self.layout.reports, symbol, days, key)
        with self.lock:
            windows[symbol] = item

    def _run(self, symbol: str, job: _Job) -> None:
        cached = False
        try:
            days = self.data["center"]["market"]["days"]
            for event in detail_events(self.layout, symbol, days):
                if event["stage"] == "FINAL":
                    self._orders(symbol, event["detail"])
                    packet = save_review(
                        self.layout, self.bundle, self.data, symbol, event["detail"]
                    )
                    cached = event["detail"]["status"] not in {"UNAVAILABLE", "CONFLICT"}
                    job.send(dict(stage="FINAL", symbol=symbol, cached=False, **packet))
                else:
                    job.send({**event, "symbol": symbol})
        except Exception:
            job.send(dict(stage="ERROR", symbol=symbol, error=self.failure))
        finally:
            with self.lock, job.condition:
                job.complete = True
                job.expires = monotonic() + CACHE_SECONDS if cached else 0.0
                job.condition.notify_all()

    def _prepared(self, symbol: str) -> _Job | None:
        """Reuse a verified daily review only for the remainder of its original TTL."""
        center = self.data["center"]
        detail = center.get("details", {}).get(symbol)
        if (
            not detail
            or detail["symbol"] != symbol
            or detail["trade_date"] != center["market"]["day"]
            or detail["status"] in {"UNAVAILABLE", "CONFLICT"}
        ):
            return None
        remaining = _remaining(detail["decision_time"])
        if not remaining:
            return None
        expires = monotonic() + remaining
        packet = save_review(self.layout, self.bundle, self.data, symbol, detail)
        line = _line(dict(stage="FINAL", symbol=symbol, cached=True, **packet))
        return _Job(updates=[line], complete=True, expires=expires)

    def get(self, symbol: str, force: bool) -> Iterator[bytes]:
        with self.lock:
            existing = self.jobs.get(symbol)
            if existing and not existing.complete:
                return existing.stream()
            if existing is None and not force and self.data.get("diary"):
                try:
                    existing = self._prepared(symbol)
                except Exception:
                    # Match the live worker's failure boundary on a damaged local receipt.
                    return iter([_line(dict(stage="ERROR", symbol=symbol, error=self.failure))])
                if existing:
                    self._reserve()
                    self.jobs[symbol] = existing
            if existing and not force and existing.expires > monotonic():
                self.jobs.move_to_end(symbol)
                return iter([_line({"stage": "CACHE", "symbol": symbol}), existing.updates[-1]])
            if sum(not j.complete for j in self.jobs.values()) >= MAX_ACTIVE:
                raise HTTPException(429, "busy")
            if symbol not in self.jobs:
                self._reserve()
            job = _Job()
            self.jobs[symbol] = job
            Thread(target=self._run, args=(symbol, job), daemon=True).start()
            return job.stream()

    def _reserve(self) -> None:
        if len(self.jobs) >= CACHE_ITEMS:
            del self.jobs[next(k for k, j in self.jobs.items() if j.complete)]


class ContextCache(ReviewCache):
    """Use independent jobs so a slow source cannot block the core assessment."""

    failure = "CONTEXT_UNAVAILABLE"

    def _prepared(self, symbol: str) -> _Job | None:
        center = self.data["center"]
        row = center.get("research", {}).get(symbol)
        if (
            not row
            or row["symbol"] != symbol
            or row["day"] != center["market"]["day"]
            or not any(not a["error"] for a in row["attempts"])
        ):
            return None
        remaining = _remaining(row["observed"])
        if not remaining:
            return None
        line = _line(dict(stage="FINAL", symbol=symbol, receipt=row["sha"]))
        return _Job(updates=[line], complete=True, expires=monotonic() + remaining)

    def _run(self, symbol: str, job: _Job) -> None:
        cached = False
        try:
            for event in collect_context(self.layout, self.data, symbol):
                if event["stage"] == "FINAL":
                    cached = any(not a["error"] for a in event["attempts"])
                job.send(event)
        except Exception:
            job.send(dict(stage="ERROR", symbol=symbol, error=self.failure))
        finally:
            with self.lock, job.condition:
                job.complete = True
                job.expires = monotonic() + CACHE_SECONDS if cached else 0.0
                job.condition.notify_all()


def create_center(
    layout: LakeLayout,
    bundle: str,
    data: Row,
    *,
    port: int,
    network: bool,
    repo: Path | None = None,
    pulse: Callable[[bool], Row] | None = None,
    validation: Callable[[str], bytes] | None = None,
) -> FastAPI:
    if network and data["sample"]:
        raise ValueError("fictional examples cannot be sent to public providers")
    host = f"127.0.0.1:{port}"
    token = token_urlsafe(32) if network else None
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    raw = render(data, session=token)
    if "orders" in data.get("workbench", {}):
        # Interactive stock requests may add receipts. Never mutate the pinned HTML inputs.
        layer = data["workbench"]
        data = {**data, "workbench": {**layer, "orders": dict(layer["orders"])}}
    stock_cache = ReviewCache(layout, bundle, data)
    context_cache = ContextCache(layout, bundle, data)
    analyzed: dict[str, Row] = {}
    consent_lock = Lock()
    headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "frame-ancestors 'none'",
    }

    if validation is not None:
        from ashare_decision_engine.interfaces.validation_render import EDITION, link

        if not token or pulse is None or "workbench" not in data:
            raise ValueError("validation requires the foreground workbench")
        raw = link(raw)

        @app.get("/validation")
        def monthly_review(request: Request) -> Response:
            if request.headers.get("host") != host or not token:
                raise HTTPException(403, "local only")
            return Response(content=validation(token), media_type="text/html", headers=headers)

    if pulse is not None and "workbench" in data:
        # The local launcher can discover an existing operator session without
        # retrieving the HTML, session token, stock selection or personal data.
        @app.head("/")
        def version(request: Request) -> Response:
            if request.headers.get("host") != host:
                raise HTTPException(403, "local only")
            return Response(
                headers={
                    **headers,
                    "X-Research-View": data["workbench"]["version"],
                    "X-Research-Presentation": "2.2",
                    **(
                        {"X-Research-Validation": "2.1", "X-Research-Edition": EDITION}
                        if validation
                        else {}
                    ),
                    "X-Research-Seed": data["workbench"]["seed"],
                    "X-Research-Workspace": data["workbench"].get("sha", ""),
                }
            )

    @app.get("/")
    def home(request: Request) -> Response:
        if request.headers.get("host") != host:
            raise HTTPException(403, "local only")
        return Response(content=raw, media_type="text/html", headers=headers)

    def check_session(request: Request) -> None:
        h = request.headers
        if (
            not token
            or h.get("host") != host
            or h.get("origin") != "http://" + host
            or not compare_digest(h.get("x-research-session", "").encode(), token.encode())
            or h.get("sec-fetch-site", "same-origin") != "same-origin"
        ):
            raise HTTPException(403, "local research session required")

    if pulse is not None:

        @app.post("/local/refresh")
        def check_update(request: Request) -> Response:
            check_session(request)
            return Response(
                content=canonical_json_bytes(pulse(request.headers.get("x-repair") == "1")),
                media_type="application/json",
                headers=headers,
            )

    def authorize(symbol: str, request: Request) -> None:
        check_session(request)
        if symbol not in data["center"]["rows"]:
            raise HTTPException(404, "outside this universe")
        if last_cutoff(datetime.now(UTC)) > date.fromisoformat(data["center"]["through"]):
            raise HTTPException(409, "refresh the market panel first")

    @app.post("/local/review/{symbol}")
    def review(symbol: str, request: Request) -> StreamingResponse:
        authorize(symbol, request)
        return StreamingResponse(
            stock_cache.get(symbol, request.headers.get("x-refresh") == "1"),
            media_type="application/x-ndjson",
            headers=headers,
        )

    def bind(symbol: str, digest: str) -> Row:
        base = data["center"]
        packet = stock_cache.latest(symbol)
        detail = packet["detail"] if packet else base["details"].get(symbol)
        record = research(layout, data, symbol, digest, detail)
        record["detail"] = detail["sha"] if detail else None
        fingerprint = record["news"]["fingerprint"]
        prior = base.get("research", {}).get(symbol, {}).get("sentiment", {})
        if prior.get("fingerprint") == fingerprint:
            record["sentiment"] = prior
        if fingerprint in analyzed:
            record["sentiment"] = analyzed[fingerprint]
        return record

    def stream(symbol: str, events: Iterator[bytes]) -> Iterator[bytes]:
        try:
            for raw_line in events:
                event = json.loads(raw_line)
                if event["stage"] == "FINAL":
                    record = bind(symbol, event["receipt"])
                    yield _line(dict(stage="FINAL", symbol=symbol, research=record))
                else:
                    yield raw_line
        except Exception:
            yield _line(dict(stage="ERROR", symbol=symbol, error="CONTEXT_UNAVAILABLE"))

    @app.post("/local/context/{symbol}")
    def context(symbol: str, request: Request) -> StreamingResponse:
        authorize(symbol, request)
        if request.headers.get("x-rebind") == "1":
            event = context_cache.latest(symbol)
            if not event:
                raise HTTPException(409, "context expired")
            events = iter([_line(event)])
        else:
            events = context_cache.get(symbol, request.headers.get("x-refresh") == "1")
        return StreamingResponse(
            stream(symbol, events), media_type="application/x-ndjson", headers=headers
        )

    @app.post("/local/sentiment/{symbol}")
    def sentiment(symbol: str, request: Request) -> Response:
        authorize(symbol, request)
        if request.headers.get("x-consent") != "paid-public-titles-v1":
            raise HTTPException(403, "explicit transmission and payment required")
        # Rebuild from server-held observations only. Never forward a client-provided prompt.
        event = context_cache.latest(symbol)
        if not event:
            raise HTTPException(409, "refresh public titles first")
        if not consent_lock.acquire(blocking=False):
            raise HTTPException(429, "model call in progress")
        try:
            from ashare_decision_engine.orchestration.diagnosis_sentiment import analyze

            current = bind(symbol, event["receipt"])
            news = current["news"]
            key = news["fingerprint"]
            if (
                not news["items"]
                or request.headers.get("x-titles") != key
                or request.headers.get("x-context") != current["sha"]
            ):
                raise HTTPException(409, "title batch changed")
            if "sentiment" in current:
                result = current["sentiment"]
            else:
                result = analyze(
                    layout, news, repo=repo, allow_paid_call=True, allow_source_transmission=True
                )
                if result.get("error") != "CREDENTIAL":
                    analyzed[key] = result
            return Response(content=_line(result), media_type="application/json", headers=headers)
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "analysis unavailable") from None
        finally:
            consent_lock.release()

    from ashare_decision_engine.interfaces import diagnosis_agent_api

    def agent_snapshot(symbol: str) -> tuple[Row | None, Row | None]:
        center = data["center"]
        latest = stock_cache.latest(symbol)
        detail = latest["detail"] if latest else center["details"].get(symbol)
        context = context_cache.latest(symbol)
        digest = (
            context["receipt"] if context else center.get("research", {}).get(symbol, {}).get("sha")
        )
        return detail, research(layout, data, symbol, digest, detail) if digest else None

    diagnosis_agent_api.register(
        app,
        layout,
        repo,
        data,
        bundle,
        headers=headers,
        authorize=authorize,
        snapshot=agent_snapshot,
        lock=consent_lock,
    )
    if "workbench" in data and not data["sample"]:
        from ashare_decision_engine.interfaces import diagnosis_paper_api

        diagnosis_paper_api.register(
            app, layout, data, bundle, headers=headers, authorize=authorize, snapshot=agent_snapshot
        )
    return app
