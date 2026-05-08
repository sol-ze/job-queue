"""HTTP routes for jobs. Thin layer: validate → call repo → return DTO."""
from __future__ import annotations

from datetime import datetime
from uuid import UUID

import structlog
from fastapi import APIRouter, Query, status

from job_queue import jobs_repo
from job_queue.errors import ApiError
from job_queue.models import CreateJobRequest, JobResponse, JobStatus

log = structlog.get_logger()
router = APIRouter(prefix="/jobs", tags=["jobs"])


@router.post("", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def create_job(body: CreateJobRequest) -> JobResponse:
    job = await jobs_repo.create_job(
        job_type=body.type,
        payload=body.payload,
        priority=body.priority,
        max_attempts=body.max_attempts,
        idempotency_key=body.idempotency_key,
        available_at=body.available_at,
    )
    log.info(
        "job_created",
        job_id=str(job.id),
        type=job.type,
        status=job.status.value,
        idempotent=body.idempotency_key is not None,
    )
    return job


@router.get("/{job_id}", response_model=JobResponse)
async def get_job(job_id: UUID) -> JobResponse:
    job = await jobs_repo.get_job(job_id)
    if job is None:
        raise ApiError(status_code=404, code="job_not_found", message=f"Job {job_id} not found.")
    return job


@router.get("", response_model=list[JobResponse])
async def list_jobs(
    status_filter: JobStatus | None = Query(None, alias="status"),
    type_filter: str | None = Query(None, alias="type", min_length=1, max_length=100),
    limit: int = Query(50, ge=1, le=200),
    cursor: datetime | None = Query(None, description="ISO-8601 created_at of last seen row"),
) -> list[JobResponse]:
    """List jobs newest-first per brief filters (status, type)."""
    return await jobs_repo.list_jobs(
        status=status_filter, job_type=type_filter, limit=limit, cursor=cursor
    )


# ────────────────────────────────────────────────────────────────────────────
# State-changing actions. POST (not PUT/PATCH) because these are commands, not
# partial state edits — see DECISIONS.md.
# ────────────────────────────────────────────────────────────────────────────


@router.post("/{job_id}/cancel", response_model=JobResponse)
async def cancel_job(job_id: UUID) -> JobResponse:
    """Brief: 'Cancel a pending/scheduled job.'

    Cancellable from: pending, scheduled.
    409 if job is processing/completed/failed/cancelled.
    """
    job = await jobs_repo.cancel_job(job_id)
    if job is not None:
        log.info("job_cancelled", job_id=str(job_id))
        return job

    # Distinguish 404 (no such job) from 409 (wrong state) for clearer client errors.
    if not await jobs_repo.job_exists(job_id):
        raise ApiError(status_code=404, code="job_not_found", message=f"Job {job_id} not found.")
    raise ApiError(
        status_code=409,
        code="invalid_state_for_cancel",
        message="Job can only be cancelled while it is pending or scheduled. Already-running, completed, failed, or cancelled jobs cannot be cancelled.",
    )


@router.post("/{job_id}/retry", response_model=JobResponse)
async def retry_job(job_id: UUID) -> JobResponse:
    """Brief: 'Retry a failed job.' Resets attempts to 0 and re-queues immediately. 409 if not failed."""
    job = await jobs_repo.retry_job(job_id)
    if job is not None:
        log.info("job_retry_requested", job_id=str(job_id))
        return job

    if not await jobs_repo.job_exists(job_id):
        raise ApiError(status_code=404, code="job_not_found", message=f"Job {job_id} not found.")
    raise ApiError(
        status_code=409,
        code="invalid_state_for_retry",
        message="Only failed jobs can be retried.",
    )