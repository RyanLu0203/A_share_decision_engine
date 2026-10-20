"""Local read-only API over persisted daily reports; never evaluates investment logic."""

from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict
from starlette.middleware.trustedhost import TrustedHostMiddleware

from ashare_decision_engine.interfaces.snapshots import SnapshotReader, SnapshotUnavailable
from ashare_decision_engine.observability.readiness import RuntimeReadiness, check_runtime
from ashare_decision_engine.reporting.daily import DailyDecisionReport
from ashare_decision_engine.storage.daily_decision import LoadedDailyDecisionSnapshot
from ashare_decision_engine.storage.layout import LakeLayout
from ashare_decision_engine.storage.partitioned_manifest import ManifestRef


class SnapshotView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    manifest: ManifestRef
    report: DailyDecisionReport
    integrity: Literal["PERSISTED_BYTES_VALIDATED_NOT_FACTORY_REPLAYED"] = "PERSISTED_BYTES_VALIDATED_NOT_FACTORY_REPLAYED"
    actionable: Literal[False] = False
    execution_authorized: Literal[False] = False


class HistoryView(BaseModel):
    items: list[SnapshotView]
    limit: int
    offset: int
    next_offset: int | None


def _view(loaded: LoadedDailyDecisionSnapshot) -> SnapshotView:
    return SnapshotView(manifest=loaded.reference, report=loaded.report)


def create_app(layout: LakeLayout) -> FastAPI:
    reader = SnapshotReader(layout)
    app = FastAPI(title="A-share research snapshots", version="1.0", docs_url=None, redoc_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])

    @app.middleware("http")
    async def local_read_only(request: Request, call_next):  # type: ignore[no-untyped-def]
        origin = request.headers.get("origin")
        if request.method not in {"GET", "HEAD"}:
            return JSONResponse({"detail": "read-only interface"}, status_code=405)
        if origin and urlsplit(origin).netloc != request.headers.get("host"):
            return JSONResponse({"detail": "cross-origin requests disabled"}, status_code=403)
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        )
        return response

    @app.exception_handler(SnapshotUnavailable)
    async def unavailable(_request: Request, _error: SnapshotUnavailable) -> JSONResponse:
        return JSONResponse({"detail": "snapshot integrity unavailable; run offline replay"}, status_code=503)

    @app.get("/api/runs", response_model=HistoryView)
    def history(
        limit: Annotated[int, Query(ge=1, le=50)] = 20,
        offset: Annotated[int, Query(ge=0, le=100_000)] = 0,
    ) -> HistoryView:
        items = reader.history(limit=limit, offset=offset)
        return HistoryView(items=[_view(item) for item in items], limit=limit, offset=offset,
                           next_offset=offset + limit if len(items) == limit else None)

    @app.get("/api/health")
    def health() -> dict[str, str]:
        # Liveness must work even when dependencies are absent or unavailable.
        return {"status": "ALIVE", "scope": "PROCESS_ONLY"}

    @app.get("/api/ready", response_model=RuntimeReadiness,
             responses={503: {"model": RuntimeReadiness}})
    def ready(response: Response) -> RuntimeReadiness:
        result = check_runtime(layout)
        if result.status != "RUNTIME_READY":
            response.status_code = 503
        return result

    @app.get("/api/runs/{run_id}", response_model=SnapshotView)
    def snapshot(run_id: str) -> SnapshotView:
        try:
            loaded = reader.get(run_id)
        except SnapshotUnavailable:
            raise
        except ValueError as error:
            raise HTTPException(422, "invalid run identity") from error
        if loaded is None:
            raise HTTPException(404, "snapshot not found")
        return _view(loaded)

    @app.get("/api/runs/{run_id}/report")
    def report_download(run_id: str) -> Response:
        # The same persisted, validated report; no Markdown/HTML execution in the browser.
        view = snapshot(run_id)
        return Response(view.report.model_dump_json(indent=2), media_type="application/json",
                        headers={"Content-Disposition": 'attachment; filename="research-report.json"'})

    assets = Path(__file__).parent / "static"
    app.mount("/assets", StaticFiles(directory=assets), name="assets")

    @app.get("/", include_in_schema=False)
    def index() -> FileResponse:
        return FileResponse(assets / "index.html")

    return app
