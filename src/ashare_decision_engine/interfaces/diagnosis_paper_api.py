"""Session-scoped local journal. No portfolio input is accepted by any external client."""

# ruff: noqa: RUF001
from __future__ import annotations

import json
from collections.abc import Callable
from threading import Lock
from time import monotonic

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from ashare_decision_engine.features.paper_account import Refused
from ashare_decision_engine.orchestration import diagnosis_paper as paper
from ashare_decision_engine.reporting import paper_ledger
from ashare_decision_engine.reporting.diagnosis_evidence import Row
from ashare_decision_engine.storage._decision_snapshot_io import canonical_json_bytes
from ashare_decision_engine.storage.layout import LakeLayout


def register(
    app: FastAPI,
    layout: LakeLayout,
    data: Row,
    bundle: str,
    *,
    headers: dict[str, str],
    authorize: Callable[[str, Request], None],
    snapshot: Callable[[str], tuple[Row | None, Row | None]],
) -> None:
    seed = data["workbench"]["seed"]
    lock = Lock()
    last = 0.0
    run: Row = {}

    def execute(payload: Row) -> Row:
        nonlocal last, run
        if not lock.acquire(blocking=False):
            raise HTTPException(409, "模拟账户正在更新")
        try:
            mode = payload["kind"]
            if mode == "VIEW" and set(payload) == {"kind"}:
                return {**paper_ledger.read(layout.reports, seed).review(), "settlement": run}
            if mode == "AUDIT" and set(payload) == {"kind"}:
                return {**paper.replay(layout, seed), "audited": True, "settlement": run}
            tip = payload.pop("tip")
            if mode == "SETTLE" and set(payload) == {"kind"}:
                if paper_ledger.read(layout.reports, seed).tip != tip:
                    raise Refused("账户状态已变化，请刷新")
                if last and monotonic() - last < 60:
                    raise Refused("刚核过收盘，请稍后再试")
                last = monotonic()
                run = paper.settle(layout, seed, bundle, data)
                return {**paper_ledger.read(layout.reports, seed).review(), "settlement": run}
            latest = None
            if mode == "BUY":
                detail, context = snapshot(payload["symbol"])
                latest = dict(detail=(detail or {}).get("sha"), context=(context or {}).get("sha"))
            return {
                **paper.submit(layout, seed, bundle, data, tip, payload, latest=latest),
                "settlement": run,
            }
        except HTTPException:
            raise
        except Refused as exc:
            raise HTTPException(409, str(exc)) from None
        except (KeyError, TypeError, ValueError):
            raise HTTPException(400, "参数无效或本地记录与原始证据不符") from None
        except Exception:
            raise HTTPException(503, "账本暂不可用，请先复核凭证") from None
        finally:
            lock.release()

    @app.post("/local/paper")
    async def journal(request: Request) -> Response:
        authorize(next(iter(data["center"]["rows"])), request)
        if request.headers.get("content-type") != "application/json":
            raise HTTPException(415, "仅接受本地 JSON 操作")
        raw = bytearray()
        async for part in request.stream():
            raw.extend(part)
            if len(raw) > 4096:
                raise HTTPException(413, "模拟记录过长")
        try:
            payload = json.loads(raw)
        except (ValueError, RecursionError):
            raise HTTPException(400, "模拟参数无效") from None
        if not isinstance(payload, dict):
            raise HTTPException(400, "缺少模拟记录")
        return Response(
            content=canonical_json_bytes(await run_in_threadpool(execute, payload)),
            media_type="application/json",
            headers=headers,
        )
