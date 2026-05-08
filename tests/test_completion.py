"""Brief test #2: Job completion flow.

Proves: POST → claim → mark_completed updates status, result, and completed_at,
and that the worker's claim query atomically transitions pending → processing.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_claim_transitions_pending_to_processing(client: AsyncClient) -> None:
    from job_queue.worker_repo import claim_jobs

    create = await client.post("/jobs", json={"type": "email", "payload": {"to": "a@b.c"}})
    job_id = create.json()["id"]

    rows = await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    assert len(rows) == 1
    assert str(rows[0]["id"]) == job_id
    assert rows[0]["attempts"] == 1  # incremented on claim

    fetched = (await client.get(f"/jobs/{job_id}")).json()
    assert fetched["status"] == "processing"
    assert fetched["picked_by"] == "test-worker"
    assert fetched["lease_expires_at"] is not None


@pytest.mark.asyncio
async def test_mark_completed_sets_result_and_completed_at(client: AsyncClient) -> None:
    from job_queue.worker_repo import claim_jobs, mark_completed

    create = await client.post("/jobs", json={"type": "email", "payload": {"to": "a@b.c"}})
    job_id = create.json()["id"]

    await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    await mark_completed(rows_id := __import__("uuid").UUID(job_id), {"sent": True})

    fetched = (await client.get(f"/jobs/{job_id}")).json()
    assert fetched["status"] == "completed"
    assert fetched["result"] == {"sent": True}
    assert fetched["completed_at"] is not None
    assert fetched["last_error"] is None
    assert fetched["lease_expires_at"] is None


@pytest.mark.asyncio
async def test_claim_returns_empty_when_no_eligible_jobs(client: AsyncClient) -> None:
    from job_queue.worker_repo import claim_jobs

    rows = await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    assert rows == []


@pytest.mark.asyncio
async def test_scheduled_job_not_picked_before_its_time(client: AsyncClient) -> None:
    """Future-dated jobs must NOT be claimed early. Critical brief invariant."""
    from datetime import datetime, timedelta, timezone

    from job_queue.worker_repo import claim_jobs

    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    await client.post(
        "/jobs",
        json={"type": "email", "payload": {"to": "later@b.c"}, "available_at": future},
    )

    rows = await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    assert rows == []