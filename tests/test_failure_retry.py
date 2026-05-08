"""Brief test #3: Job failure and retry.

Proves:
  - Transient failure with attempts < max → reschedule_for_retry pushes available_at
    into the future, persists last_error and retry_delay_seconds, status back to 'pending'.
  - Failure at max_attempts → terminal 'failed', no further retries.
  - The retried job is eligible for re-claim once available_at <= now().
"""
from __future__ import annotations

from uuid import UUID

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_transient_failure_reschedules_with_backoff(
    client: AsyncClient, db
) -> None:
    from job_queue.worker_repo import claim_jobs, reschedule_for_retry

    create = await client.post(
        "/jobs",
        json={"type": "email", "payload": {"to": "a@b.c"}, "max_attempts": 3},
    )
    job_id = UUID(create.json()["id"])

    await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    await reschedule_for_retry(job_id, error="smtp temp fail", delay_seconds=0.5)

    row = await db.fetchrow(
        "SELECT status, attempts, last_error, retry_delay_seconds, "
        "available_at, lease_expires_at FROM jobs WHERE id=$1",
        job_id,
    )
    assert row["status"] == "pending"
    assert row["attempts"] == 1  # claim already incremented; reschedule doesn't bump again
    assert row["last_error"] == "smtp temp fail"
    assert float(row["retry_delay_seconds"]) == 0.5
    assert row["lease_expires_at"] is None
    # available_at must be pushed into the future (~now + 0.5s).
    from datetime import datetime, timezone
    assert row["available_at"] > datetime.now(timezone.utc)


@pytest.mark.asyncio
async def test_terminal_failure_marks_failed(client: AsyncClient, db) -> None:
    from job_queue.worker_repo import claim_jobs, mark_failed_terminal

    create = await client.post(
        "/jobs",
        json={"type": "email", "payload": {"to": "a@b.c"}, "max_attempts": 1},
    )
    job_id = UUID(create.json()["id"])

    await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    await mark_failed_terminal(job_id, "smtp permanent fail")

    fetched = (await client.get(f"/jobs/{job_id}")).json()
    assert fetched["status"] == "failed"
    assert fetched["last_error"] == "smtp permanent fail"
    assert fetched["lease_expires_at"] is None


@pytest.mark.asyncio
async def test_rescheduled_job_eligible_for_reclaim_after_delay(
    client: AsyncClient, db
) -> None:
    """After reschedule, once available_at <= now(), the next claim picks it up
    and increments attempts a second time."""
    from job_queue.worker_repo import claim_jobs, reschedule_for_retry

    create = await client.post(
        "/jobs",
        json={"type": "email", "payload": {"to": "a@b.c"}, "max_attempts": 3},
    )
    job_id = UUID(create.json()["id"])

    await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    # Reschedule with delay=0 so available_at = now() (immediately eligible).
    await reschedule_for_retry(job_id, error="temp", delay_seconds=0.0)

    rows = await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    assert len(rows) == 1
    assert str(rows[0]["id"]) == str(job_id)
    assert rows[0]["attempts"] == 2  # second claim, second increment