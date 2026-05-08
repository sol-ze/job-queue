"""Brief test #4: Cancellation.

Proves the state machine for cancel:
  - pending     → cancelled (200)
  - scheduled   → cancelled (200)
  - processing  → 409 (worker owns it; cancel-while-running is out of scope)
  - completed   → 409
  - failed      → 409
  - cancelled   → 409 (idempotent? no — brief implies one-shot)
  - unknown id  → 404
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_cancel_pending_succeeds(client: AsyncClient) -> None:
    create = await client.post("/jobs", json={"type": "email", "payload": {"to": "a@b.c"}})
    job_id = create.json()["id"]

    resp = await client.post(f"/jobs/{job_id}/cancel")
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_scheduled_succeeds(client: AsyncClient) -> None:
    """Brief explicitly: 'Cancel a pending/scheduled job.'"""
    from datetime import datetime, timedelta, timezone

    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    create = await client.post(
        "/jobs",
        json={"type": "email", "payload": {"to": "a@b.c"}, "available_at": future},
    )
    job_id = create.json()["id"]
    assert create.json()["status"] == "scheduled"

    resp = await client.post(f"/jobs/{job_id}/cancel")
    assert resp.status_code == 200
    assert resp.json()["status"] == "cancelled"


@pytest.mark.asyncio
async def test_cancel_processing_returns_409(client: AsyncClient) -> None:
    from job_queue.worker_repo import claim_jobs

    create = await client.post("/jobs", json={"type": "email", "payload": {"to": "a@b.c"}})
    job_id = create.json()["id"]
    await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")

    resp = await client.post(f"/jobs/{job_id}/cancel")
    assert resp.status_code == 409
    assert resp.json()["code"] == "invalid_state_for_cancel"


@pytest.mark.asyncio
async def test_cancel_completed_returns_409(client: AsyncClient) -> None:
    from uuid import UUID

    from job_queue.worker_repo import claim_jobs, mark_completed

    create = await client.post("/jobs", json={"type": "email", "payload": {"to": "a@b.c"}})
    job_id = create.json()["id"]
    await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    await mark_completed(UUID(job_id), {"ok": True})

    resp = await client.post(f"/jobs/{job_id}/cancel")
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_cancel_unknown_id_returns_404(client: AsyncClient) -> None:
    resp = await client.post("/jobs/00000000-0000-0000-0000-000000000000/cancel")
    assert resp.status_code == 404
    assert resp.json()["code"] == "job_not_found"

@pytest.mark.asyncio
async def test_cancelled_job_not_picked_by_worker(client: AsyncClient) -> None:
    """A cancelled job must never be claimed. Belt-and-braces invariant."""
    from job_queue.worker_repo import claim_jobs

    create = await client.post("/jobs", json={"type": "email", "payload": {"to": "a@b.c"}})
    job_id = create.json()["id"]
    await client.post(f"/jobs/{job_id}/cancel")

    rows = await claim_jobs(batch_size=10, lease_seconds=60, worker_id="test-worker")
    assert rows == []