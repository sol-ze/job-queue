"""FastAPI app entrypoint."""
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI

from job_queue import jobs_repo
from job_queue.db import close_pool, init_pool
from job_queue.errors import ApiError, register_error_handlers
from job_queue.logging_config import configure_logging
from job_queue.middleware import RequestIDMiddleware
from job_queue.routes_jobs import router as jobs_router

# Configure logging at import time — middleware logs request.start before
# lifespan startup completes, so structlog must already be wired.
configure_logging()

log = structlog.get_logger()


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_pool()
    yield
    await close_pool()


app = FastAPI(title="Job Queue", version="0.1.0", lifespan=lifespan)
app.add_middleware(RequestIDMiddleware)
register_error_handlers(app)
app.include_router(jobs_router)


@app.get("/")
async def root() -> dict[str, str]:
    return {"name": "job-queue", "status": "ok", "version": "0.1.0"}


@app.get("/health")
async def health() -> dict:
    """Brief: 'Health check with queue statistics.'

    200 with status='ok' when DB is reachable. 503 with status='degraded' otherwise —
    so load balancers / k8s readiness probes can pull this pod out of rotation.
    Queue stats double as a quick operational dashboard.
    """
    try:
        stats = await jobs_repo.queue_stats()
    except Exception as exc:  # noqa: BLE001 — DB unreachable is the whole point of health
        log.error("health_db_unreachable", error=str(exc))
        raise ApiError(
            status_code=503,
            code="db_unreachable",
            message="Database is not reachable.",
        )

    return {
        "status": "ok",
        "db": "ok",
        "queue": stats,
    }