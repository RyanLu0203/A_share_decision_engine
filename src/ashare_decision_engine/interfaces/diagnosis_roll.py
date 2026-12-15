"""Swap a verified daily snapshot on a new local page visit. No polling or scheduled tasks."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from threading import Lock

from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Receive, Scope, Send

from ashare_decision_engine.interfaces.diagnosis_service import create_center
from ashare_decision_engine.orchestration import (
    diagnosis_daily,
    diagnosis_market,
    diagnosis_month,
    diagnosis_recheck,
)
from ashare_decision_engine.reporting import diagnosis_diary as diary
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.storage.layout import LakeLayout


class DailyCenter:
    """Preserve earlier readers and invalidate old sessions at the evidence boundary."""

    def __init__(
        self,
        layout: LakeLayout,
        repo: Path,
        seed: str,
        *,
        port: int,
        count: int,
        watch: str | None,
        emit: Callable[[Row], None],
    ) -> None:
        self.layout = layout
        self.repo = repo
        self.seed = seed
        self.port = port
        self.count = count
        self.watch = watch
        self.emit = emit
        self._refresh_lock = Lock()
        self.current: ASGIApp
        self.refresh()

    def due(self) -> bool:
        now = datetime.now(UTC)
        until = diagnosis_market.last_cutoff(now)
        return (
            self.through < until
            or self.cohort != diagnosis_month.target(until, now)
            or (self.next_check is not None and now >= self.next_check)
            or (not self.online and not self.late_attempt)
        )

    def refresh(self) -> None:
        with self._refresh_lock:
            if hasattr(self, "current") and not self.due():
                return
            bundle, data, run = diagnosis_daily.cycle(
                self.layout,
                self.seed,
                count=self.count,
                watch=self.watch,
                network=True,
                revisit=True,
                emit=self.emit,
            )
            entries = diary.history(self.layout, self.seed)
            meta = [
                {
                    k: r[k]
                    for k in (
                        "day",
                        "through",
                        "month",
                        "bundle",
                        "error",
                        "phase",
                        "finished",
                        "reviewed",
                        "sha",
                    )
                }
                for r in entries[:30]
            ]
            online = not run["error"]
            view = {**data, "diary": meta}
            server = create_center(
                self.layout, bundle, view, port=self.port, network=online, repo=self.repo
            )
            self.through = date.fromisoformat(data["center"]["through"])
            self.cohort = data["date"][:7]
            self.day = data["center"]["market"]["day"]
            self.next_check = diagnosis_recheck.next_check(
                data["center"], entries, bundle, self.count, self.watch
            )
            self.late_attempt = bool(run.get("lateCheck"))
            self.online = online
            self.bundle = bundle
            self.current = server

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == "/" and scope["method"] == "GET":
            headers = Headers(scope=scope)
            if (
                headers.get("host") == f"127.0.0.1:{self.port}"
                and headers.get("sec-fetch-site") in {"none", "same-origin"}
                and headers.get("sec-fetch-mode") == "navigate"
                and self.due()
            ):
                await run_in_threadpool(self.refresh)
        await self.current(scope, receive, send)
