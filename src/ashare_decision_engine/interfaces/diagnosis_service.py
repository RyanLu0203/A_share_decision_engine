"""Opt-in loopback-only stock review. Independent of the P11 read-only API."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from secrets import compare_digest, token_urlsafe
from threading import Condition, Lock, Thread
from time import monotonic

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse

from ashare_decision_engine.orchestration.diagnosis_detail import detail_events
from ashare_decision_engine.orchestration.diagnosis_market import last_cutoff
from ashare_decision_engine.reporting.diagnosis_center import save_review
from ashare_decision_engine.reporting.diagnosis_demo import render
from ashare_decision_engine.reporting.diagnosis_evidence import Row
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


class ReviewCache:
    """Coalesce identical requests. A client disconnect never aborts an audit receipt."""

    def __init__(self, layout: LakeLayout, bundle: str, data: Row):
        self.layout = layout
        self.bundle = bundle
        self.data = data
        self.jobs: OrderedDict[str, _Job] = OrderedDict()
        self.lock = Lock()

    def _run(self, symbol: str, job: _Job) -> None:
        cached = False
        try:
            days = self.data["center"]["market"]["days"]
            for event in detail_events(self.layout, symbol, days):
                if event["stage"] == "FINAL":
                    packet = save_review(
                        self.layout, self.bundle, self.data, symbol, event["detail"]
                    )
                    cached = event["detail"]["status"] not in {"UNAVAILABLE", "CONFLICT"}
                    job.send(dict(stage="FINAL", symbol=symbol, cached=False, **packet))
                else:
                    job.send({**event, "symbol": symbol})
        except Exception:
            job.send(dict(stage="ERROR", symbol=symbol, error="REVIEW_UNAVAILABLE"))
        finally:
            with self.lock, job.condition:
                job.complete = True
                job.expires = monotonic() + CACHE_SECONDS if cached else 0.0
                job.condition.notify_all()

    def get(self, symbol: str, force: bool) -> Iterator[bytes]:
        with self.lock:
            existing = self.jobs.get(symbol)
            if existing and not existing.complete:
                return existing.stream()
            if existing and not force and existing.expires > monotonic():
                self.jobs.move_to_end(symbol)
                return iter([_line({"stage": "CACHE", "symbol": symbol}), existing.updates[-1]])
            if sum(not j.complete for j in self.jobs.values()) >= MAX_ACTIVE:
                raise HTTPException(429, "busy")
            if len(self.jobs) >= CACHE_ITEMS:
                del self.jobs[next(k for k, j in self.jobs.items() if j.complete)]
            job = _Job()
            self.jobs[symbol] = job
            Thread(target=self._run, args=(symbol, job), daemon=True).start()
            return job.stream()


def create_center(
    layout: LakeLayout, bundle: str, data: Row, *, port: int, network: bool
) -> FastAPI:
    if network and data["sample"]:
        raise ValueError("fictional examples cannot be sent to public providers")
    host = f"127.0.0.1:{port}"
    token = token_urlsafe(32) if network else None
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    raw = render(data, session=token)
    stock_cache = ReviewCache(layout, bundle, data)
    headers = {
        "Cache-Control": "no-store",
        "Referrer-Policy": "no-referrer",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "frame-ancestors 'none'",
    }

    @app.get("/")
    def home(request: Request) -> Response:
        if request.headers.get("host") != host:
            raise HTTPException(403, "local only")
        return Response(content=raw, media_type="text/html", headers=headers)

    @app.post("/local/review/{symbol}")
    def review(symbol: str, request: Request) -> StreamingResponse:
        h = request.headers
        if (
            not token
            or h.get("host") != host
            or h.get("origin") != "http://" + host
            or not compare_digest(h.get("x-research-session", "").encode(), token.encode())
            or h.get("sec-fetch-site", "same-origin") != "same-origin"
        ):
            raise HTTPException(403, "local research session required")
        if symbol not in data["center"]["rows"]:
            raise HTTPException(404, "outside this universe")
        if last_cutoff(datetime.now(UTC)) > date.fromisoformat(data["center"]["through"]):
            raise HTTPException(409, "refresh the market panel first")
        return StreamingResponse(
            stock_cache.get(symbol, h.get("x-refresh") == "1"),
            media_type="application/x-ndjson",
            headers=headers,
        )

    return app
