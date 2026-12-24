"""Foreground-only page refresh. Serve a verified snapshot while a later attempt runs."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock, Thread

from starlette.types import ASGIApp, Receive, Scope, Send

from ashare_decision_engine.data.providers import baostock_session
from ashare_decision_engine.interfaces.diagnosis_service import create_center
from ashare_decision_engine.interfaces.validation_live import Validation
from ashare_decision_engine.orchestration import diagnosis_market as market
from ashare_decision_engine.orchestration import diagnosis_month
from ashare_decision_engine.orchestration import diagnosis_workspace as ws
from ashare_decision_engine.reporting import diagnosis_workbench as desk
from ashare_decision_engine.reporting.diagnosis_batch import within_run
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.storage.layout import LakeLayout

MANUAL_COOLDOWN = timedelta(minutes=5)


def due(record: Row, at: datetime) -> bool:
    until = market.last_cutoff(at)
    if record["through"] != until.isoformat() or record["period"][:7] != diagnosis_month.target(
        until, at
    ):
        return True
    if record.get("nextCheck") and datetime.fromisoformat(record["nextCheck"]) <= at:
        return True
    return not record["fresh"] or not record.get("continuity")


class Workbench:
    """The browser initiates checks. No task is installed or scheduled on the host."""

    validation: Validation | None = None

    def __init__(
        self,
        layout: LakeLayout,
        repo: Path,
        seed: str,
        *,
        port: int,
        count: int,
        watch: str | None,
        study: str | None,
        emit: Callable[[Row], None],
        validation: bool = False,
        development: str | None = None,
    ) -> None:
        self.layout = layout
        self.repo = repo
        self.seed = seed
        self.port = port
        self.count = count
        self.watch = watch
        self.study = study
        self.emit = emit
        if validation:
            self.validation = Validation(layout, seed, study, development, emit)
        self.lock = Lock()
        self.busy = False
        self.failure: str | None = None
        self.activity: Row = {}
        self.last: datetime | None = None
        self.server: ASGIApp
        record = ws.latest(layout, seed, study, count, watch)
        if not record:
            record = self._acquire(False)
        self.record, self.server = self._server(record["sha"])

    def _notice(self, r: Row) -> None:
        source = r.get("source")
        self.activity = {
            k: r[k]
            for k in ("stage", "provider", "phase", "day", "symbol")
            if isinstance(r.get(k), str)
        }
        if isinstance(source, dict):
            self.activity.update(
                {k: source[k] for k in ("provider", "day", "endpoint", "error") if k in source}
            )
        self.emit(r)

    def _acquire(self, manual: bool) -> Row:
        return ws.acquire(
            self.layout,
            self.seed,
            network=True,
            count=self.count,
            watch=self.watch,
            study=self.study,
            emit=self._notice,
            repair=manual,
        )

    def _server(self, key: str) -> tuple[Row, ASGIApp]:
        record = ws.load(self.layout.reports, self.seed, key)
        data = desk.compose(self.layout, self.seed, key)
        # Confirmed supplemental receipts may have closed the last retryable gap.
        record = {
            **record,
            "nextCheck": data.get("workbench", {}).get("nextCheck", record.get("nextCheck")),
        }
        server = create_center(
            self.layout,
            record["current"],
            data,
            port=self.port,
            network=True,
            repo=self.repo,
            pulse=self.pulse,
            validation=self.validation.page if self.validation else None,
        )
        self.emit(dict(stage="WORKBENCH", **desk.summary(data)))
        return record, server

    @within_run
    def _refresh(self, manual: bool) -> None:
        try:
            updated = self._acquire(manual)
            if not updated["fresh"]:
                raise ValueError("no new verified snapshot")
            record, server = self._server(updated["sha"])
            with self.lock:
                self.record, self.server = record, server
            if self.validation:
                self.validation.check(record)
        except Exception as exc:
            self.failure = type(exc).__name__
            self.emit(dict(stage="ARCHIVED", error=self.failure))
        finally:
            with self.lock:
                self.busy = False
                self.last = datetime.now(UTC)

    def pulse(self, manual: bool = False) -> Row:
        with self.lock:
            now = datetime.now(UTC)
            wait = MANUAL_COOLDOWN if manual else ws.REFRESH_AFTER
            blocked = self.last is not None and now - self.last < wait
            # A manual check just before the close or a publication boundary
            # must not postpone the first eligible check after it.
            if (
                not manual
                and self.last is not None
                and (
                    market.last_cutoff(self.last) != market.last_cutoff(now)
                    or (
                        self.record.get("nextCheck")
                        and self.last < datetime.fromisoformat(self.record["nextCheck"]) <= now
                    )
                )
            ):
                blocked = False
            # A new panel needs both calendars. A manual refresh can't override
            # a restricted source. Cached pages and single-stock checks stay usable.
            pause = baostock_session.pause(now)
            if not self.busy and not pause and (manual or due(self.record, now)) and not blocked:
                self.busy = True
                self.failure = None
                self.activity = {"stage": "PLAN"}
                Thread(target=self._refresh, args=(manual,), daemon=True).start()
            if self.validation and not pause and not self.busy and not due(self.record, now):
                self.validation.check(self.record)
            return dict(
                **({"validation": self.validation.status()} if self.validation else {}),
                **({"sourcePause": pause} if pause else {}),
                workspace=self.record["sha"],
                day=self.record["day"],
                busy=self.busy,
                activity=self.activity,
                failure=self.failure,
                cooldown=manual and blocked,
                nextCheck=self.record.get("nextCheck"),
            )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self.server(scope, receive, send)
