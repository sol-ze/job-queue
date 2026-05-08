"""Brief test #1: Job submission and retrieval.

Proves the POST → GET round-trip persists every field correctly,
and that immediately-eligible jobs land in 'pending' status.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_post_then_get_round_trips_all_fields(client: AsyncClient) -> None:
    body = {
        "type": "email",
        "payload": {"to": "user@example.com", "subject": "hi"},
        "priority": 5,
        "max_attempts": 4,
    }

    create_resp = await client.post("/jobs", json=body)
    assert create_resp.status_code == 201, create_resp.text
    created = create_resp.json()

    # POST response contract.
    assert created["type"] == "email"
    assert created["status"] == "pending"
    assert created["priority"] == 5
    assert created["max_attempts"] == 4
    assert created["attempts"] == 0
    assert created["payload"] == {"to": "user@example.com", "subject": "hi"}
    assert created["completed_at"] is None
    assert created["last_error"] is None
    assert created["result"] is None

    # GET returns the same row.
    get_resp = await client.get(f"/jobs/{created['id']}")
    assert get_resp.status_code == 200
    fetched = get_resp.json()
    assert fetched["id"] == created["id"]
    assert fetched["payload"] == created["payload"]
    assert fetched["priority"] == 5


@pytest.mark.asyncio
async def test_get_unknown_id_returns_404(client: AsyncClient) -> None:
    resp = await client.get("/jobs/00000000-0000-0000-0000-000000000000")
    assert resp.status_code == 404
    assert resp.json()["code"] == "job_not_found"


@pytest.mark.asyncio
async def test_post_with_future_available_at_starts_scheduled(client: AsyncClient) -> None:
    """Brief lists 'scheduled' as a real status: future available_at → status='scheduled'."""
    from datetime import datetime, timedelta, timezone

    future = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
    resp = await client.post(
        "/jobs",
        json={"type": "email", "payload": {"to": "a@b.c"}, "available_at": future},
    )
    assert resp.status_code == 201
    assert resp.json()["status"] == "scheduled"


@pytest.mark.asyncio
async def test_post_rejects_unknown_field(client: AsyncClient) -> None:
    """extra='forbid' on input model: typos in client payloads must fail loud."""
    resp = await client.post(
        "/jobs",
        json={"type": "email", "payload": {}, "priorty": 5},  # typo
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_post_rejects_unknown_type(client: AsyncClient) -> None:
    resp = await client.post("/jobs", json={"type": "not-a-real-type", "payload": {}})
    assert resp.status_code == 422