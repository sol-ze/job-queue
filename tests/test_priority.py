"""Brief test #6: Priority ordering.

Proves: a high-priority job posted AFTER several low-priority jobs is claimed FIRST.
This is the core "priority queue" guarantee from the brief.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_higher_priority_claimed_first(client: AsyncClient) -> None:
    from job_queue.worker_repo import claim_jobs

    # Five low-priority jobs first.
    low_ids = []
    for i in range(5):
        r = await client.post(
            "/jobs",
            json={"type": "email", "payload": {"n": i}, "priority": 0},
        )
        low_ids.append(r.json()["id"])

    # One high-priority job posted LAST.
    vip = await client.post(
        "/jobs",
        json={"type": "email", "payload": {"n": "vip"}, "priority": 10},
    )
    vip_id = vip.json()["id"]

    # Claim ONE job — must be the VIP, not any of the older lows.
    rows = await claim_jobs(batch_size=1, lease_seconds=60, worker_id="test-worker")
    assert len(rows) == 1
    assert str(rows[0]["id"]) == vip_id


@pytest.mark.asyncio
async def test_same_priority_ties_break_by_fifo(client: AsyncClient) -> None:
    """Brief implies fairness within a priority band — older jobs win ties.
    Our claim query orders by `priority DESC, available_at ASC`, which gives FIFO."""
    from job_queue.worker_repo import claim_jobs

    first = await client.post("/jobs", json={"type": "email", "payload": {"n": 1}, "priority": 5})
    second = await client.post("/jobs", json={"type": "email", "payload": {"n": 2}, "priority": 5})

    rows = await claim_jobs(batch_size=1, lease_seconds=60, worker_id="test-worker")
    assert str(rows[0]["id"]) == first.json()["id"]
    assert first.json()["id"] != second.json()["id"]


@pytest.mark.asyncio
async def test_priority_outranks_age(client: AsyncClient) -> None:
    """Even if a low-priority job has been waiting longer, a fresh high-priority job wins."""
    import asyncio

    from job_queue.worker_repo import claim_jobs

    old_low = await client.post(
        "/jobs", json={"type": "email", "payload": {}, "priority": 0}
    )
    await asyncio.sleep(0.05)  # ensure available_at differs
    new_high = await client.post(
        "/jobs", json={"type": "email", "payload": {}, "priority": 10}
    )

    rows = await claim_jobs(batch_size=1, lease_seconds=60, worker_id="test-worker")
    assert str(rows[0]["id"]) == new_high.json()["id"]
    assert old_low.json()["id"] != new_high.json()["id"]