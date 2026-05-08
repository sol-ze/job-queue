"""Brief test #5: Idempotency.

Proves: two POSTs with the same idempotency_key return the same job id and
do NOT create a duplicate row. Different keys (or no key) create independent jobs.
"""
from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_same_key_returns_same_job(client: AsyncClient, db) -> None:
    body = {
        "type": "email",
        "payload": {"to": "a@b.c"},
        "idempotency_key": "order-42-confirmation",
    }
    first = await client.post("/jobs", json=body)
    second = await client.post("/jobs", json=body)

    assert first.status_code == 201
    assert second.status_code in (200, 201)  # either is defensible; we return 201
    assert first.json()["id"] == second.json()["id"]

    # Critical: only ONE row in the DB.
    count = await db.fetchval("SELECT COUNT(*) FROM jobs WHERE idempotency_key = $1",
                               "order-42-confirmation")
    assert count == 1


@pytest.mark.asyncio
async def test_different_keys_create_different_jobs(client: AsyncClient) -> None:
    body_a = {"type": "email", "payload": {"to": "a@b.c"}, "idempotency_key": "key-a"}
    body_b = {"type": "email", "payload": {"to": "a@b.c"}, "idempotency_key": "key-b"}

    a = await client.post("/jobs", json=body_a)
    b = await client.post("/jobs", json=body_b)

    assert a.json()["id"] != b.json()["id"]


@pytest.mark.asyncio
async def test_no_key_always_creates_new_job(client: AsyncClient) -> None:
    body = {"type": "email", "payload": {"to": "a@b.c"}}
    a = await client.post("/jobs", json=body)
    b = await client.post("/jobs", json=body)

    assert a.json()["id"] != b.json()["id"]


@pytest.mark.asyncio
async def test_key_unique_index_enforces_at_db_level(client: AsyncClient, db) -> None:
    """Belt-and-braces: even if app logic broke, the partial unique index would block dupes."""
    await client.post(
        "/jobs",
        json={"type": "email", "payload": {}, "idempotency_key": "unique-1"},
    )

    # Try to bypass the repo and INSERT directly with the same key.
    import asyncpg
    with pytest.raises(asyncpg.UniqueViolationError):
        await db.execute(
            "INSERT INTO jobs (type, payload, idempotency_key) VALUES "
            "('email', '{}'::jsonb, 'unique-1')"
        )