"""GET /health — liveness for load balancers and uptime monitors; GET /health?deep=1 also checks the database.

The plain check never touches the database: Render's health checks and uptime pingers call it every
few minutes, which would otherwise keep a serverless database (Neon) awake and use up its quota."""

from __future__ import annotations

import os
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from app.database.repositories import JobRepository

router = APIRouter()


def _collect(request: Request, deep: bool) -> tuple[int, dict]:
    container = request.app.state.container
    worker = getattr(request.app.state, "worker", None)
    body: dict = {"status": "ok", "version": os.environ.get("RENDER_GIT_COMMIT", "")[:7] or None}
    if deep:
        try:
            container.db.ping()
            with container.db.session() as session:
                body["jobs"] = JobRepository(session).counts()
            body["database"] = "ok"
        except Exception as exc:  # pragma: no cover - depends on infrastructure failure
            body.update(status="error", database=f"error: {type(exc).__name__}")
            return 503, body

    if worker is None:
        body["worker"] = "external"
    else:
        stale_after = max(30.0, container.settings.worker_poll_interval_seconds * 10)
        age = None if worker.last_heartbeat is None else round(time.time() - worker.last_heartbeat, 1)
        # an idle worker sleeps until woken, so only a busy worker with an old heartbeat is stuck
        stuck = worker.idle_since is None and (age is None or age >= stale_after)
        body["worker"] = {"running": worker.is_running, "idle": worker.idle_since is not None, "heartbeat_age_s": age}
        if not worker.is_running or stuck:
            body["status"] = "degraded"
    if body.get("jobs", {}).get("DEAD"):
        body["status"] = "degraded"
    return 200, body


@router.get("/health", include_in_schema=False)
async def health(request: Request, deep: bool = False) -> JSONResponse:
    status_code, body = await run_in_threadpool(_collect, request, deep)
    return JSONResponse(body, status_code=status_code)
