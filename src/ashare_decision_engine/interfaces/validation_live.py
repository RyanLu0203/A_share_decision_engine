"""Optional foreground-only validation companion for the existing localhost workbench."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from threading import Lock, Thread

from ashare_decision_engine.interfaces import validation_render
from ashare_decision_engine.orchestration import validation_cycle
from ashare_decision_engine.reporting import validation_development as development
from ashare_decision_engine.reporting import validation_journal as journal
from ashare_decision_engine.reporting import validation_report
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.storage.layout import LakeLayout

RETRY = timedelta(minutes=15)


class Validation:
    """An EOD update runs only on a foreground request. A failed validation cannot roll back V2."""

    def __init__(
        self,
        layout: LakeLayout,
        seed: str,
        study: str | None,
        archive: str | None,
        emit: Callable[[Row], None],
    ) -> None:
        self.layout = layout
        self.seed = seed
        self.emit = emit
        self.archive = development.load(layout.reports, archive, study) if archive else None
        self.lock = Lock()
        self.busy = False
        self.checked: str | None = None
        self.error: str | None = None
        self.reason: str | None = None
        self.last: datetime | None = None
        items = journal.load(layout.reports, seed)
        self.receipt = items[-1]["sha"] if items else None
        self.through = items[-1]["data"]["day"] if items else None
        self.registered = bool(items and items[-1]["kind"] == "SIGNAL")

    def status(self) -> Row:
        with self.lock:
            return dict(
                busy=self.busy,
                through=self.through,
                receipt=self.receipt,
                registered=self.registered,
                error=self.error,
                reason=self.reason,
            )

    def check(self, record: Row) -> None:
        """A changed market workspace can close a gap even inside the retry interval."""
        with self.lock:
            if (
                self.busy
                or not record["fresh"]
                or (self.registered and self.through == record["day"])
                or (
                    self.checked == record["sha"]
                    and self.last
                    and datetime.now(UTC) - self.last < RETRY
                )
            ):
                return
            self.busy = True
            self.error = None
            self.reason = None
            self.checked = record["sha"]
            Thread(target=self._run, args=(record["sha"],), daemon=True).start()

    def _run(self, workspace: str) -> None:
        try:
            row = validation_cycle.update(
                self.layout, self.seed, workspace, network=True, emit=self.emit
            )
            self.emit({k: row[k] for k in ("status", "stage", "error", "sha", "day")})
            items = journal.load(self.layout.reports, self.seed)
            if items:
                validation_report.build(self.layout, self.seed, save=True)
            with self.lock:
                self.error = row["error"]
                self.reason = row.get("reason")
                self.receipt = items[-1]["sha"] if items else None
                self.through = items[-1]["data"]["day"] if items else None
                self.registered = bool(items and items[-1]["kind"] == "SIGNAL")
        except Exception as exc:
            self.emit(dict(stage="VALIDATION_BLOCKED", error=type(exc).__name__))
            with self.lock:
                self.error = type(exc).__name__
        finally:
            with self.lock:
                self.busy = False
                self.last = datetime.now(UTC)

    def page(self, session: str) -> bytes:
        state = self.status()
        report = None
        if state["receipt"]:
            try:
                report = validation_report.build(self.layout, self.seed)
            except Exception as exc:
                state["error"] = type(exc).__name__
        return validation_render.render(report, self.archive, session=session, live=state)
