"""Worker-side data access. Separated from jobs_repo to keep responsibilities clear:
jobs_repo is for the API layer (CRUD); worker_repo is for the worker's state machine.
"""
from __future__ import annotations

import json
from typing import Any
from uuid import UUID

import asyncpg

from job_queue.db import connection


async def claim_jobs(
    *, batch_size: int, lease_seconds: int, worker_id: str
) -> list[asyncpg.Record]:
    """Atomically claim up to `batch_size` eligible jobs.

    Eligible = status IN ('pending', 'scheduled') AND available_at <= now().
    Both states are picked in the same query so 'scheduled' transitions directly
    to 'processing' the moment its time comes — no separate promoter loop.

    Returns rows now in `processing` status with a fresh lease.
    Stamps `picked_by = worker_id` for multi-worker auditability.
    """
    async with connection() as conn:
        async with conn.transaction():
            rows = await conn.fetch(
                """
                WITH picked AS (
                    SELECT id
                    FROM jobs
                    WHERE status IN ('pending', 'scheduled')
                      AND available_at <= now()
                    ORDER BY priority DESC, available_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT $1
                )
                UPDATE jobs j
                SET status = 'processing',
                    attempts = j.attempts + 1,
                    lease_expires_at = now() + ($2::int * interval '1 second'),
                    picked_by = $3
                FROM picked
                WHERE j.id = picked.id
                RETURNING j.id, j.type, j.payload, j.attempts, j.max_attempts;
                """,
                batch_size,
                lease_seconds,
                worker_id,
            )
            return list(rows)


async def mark_completed(job_id: UUID, result: dict[str, Any]) -> None:
    """Job finished successfully. Brief calls this state 'completed'.

    Sets completed_at to now() — brief lists this timestamp explicitly.
    """
    async with connection() as conn:
        await conn.execute(
            """
            UPDATE jobs
            SET status = 'completed',
                result = $2::jsonb,
                completed_at = now(),
                lease_expires_at = NULL,
                last_error = NULL
            WHERE id = $1
            """,
            job_id,
            json.dumps(result),
        )


async def mark_failed_terminal(job_id: UUID, error: str) -> None:
    """Job exhausted retries. Marked failed permanently."""
    async with connection() as conn:
        await conn.execute(
            """
            UPDATE jobs
            SET status = 'failed',
                last_error = $2,
                lease_expires_at = NULL
            WHERE id = $1
            """,
            job_id,
            error[:2000],
        )


async def reschedule_for_retry(job_id: UUID, *, error: str, delay_seconds: float) -> None:
    """Job failed but has retries left. Back to pending with backoff.
    Persists `delay_seconds` to retry_delay_seconds so the retry trail is queryable.

    Note: status goes back to 'pending' (not 'scheduled') even though available_at
    is in the future. Rationale: 'scheduled' is for first-time future-dated jobs;
    a retry is a continuation of an already-active job. The claim query treats
    both identically (eligible when available_at <= now()), so behavior is the same.
    """
    async with connection() as conn:
        await conn.execute(
            """
            UPDATE jobs
            SET status = 'pending',
                last_error = $2,
                lease_expires_at = NULL,
                available_at = now() + ($3 * interval '1 second'),
                retry_delay_seconds = $3
            WHERE id = $1
            """,
            job_id,
            error[:2000],
            delay_seconds,
        )


async def update_progress(job_id: UUID, progress: int) -> None:
    """Update batch progress 0-100 without changing status. Lease stays valid."""
    async with connection() as conn:
        await conn.execute(
            "UPDATE jobs SET progress = $2 WHERE id = $1",
            job_id,
            progress,
        )


async def reclaim_expired_leases() -> int:
    """Crash recovery: reset rows whose worker died mid-flight.

    Brief: 'If a worker crashes while processing a job, the job shouldn't be stuck
    in PROCESSING forever.'

    Approach: a row is considered abandoned when status='processing' AND
    lease_expires_at < now(). We flip it back to 'pending' so the next claim cycle
    picks it up. We do NOT increment `attempts` — the lost attempt is counted as
    the original claim (which already incremented), so this reclaim is free.

    Returns the number of rows reclaimed (for logging/metrics).

    Race-safety: multiple workers may run this concurrently. The WHERE clause
    serves as an atomic guard — a row only flips once because the second sweeper
    sees status='pending' and skips it. No SELECT FOR UPDATE needed.
    """
    async with connection() as conn:
        rows = await conn.fetch(
            """
            UPDATE jobs
            SET status = 'pending',
                lease_expires_at = NULL,
                last_error = COALESCE(last_error, '') ||
                             CASE WHEN last_error IS NULL OR last_error = ''
                                  THEN 'Lease expired (worker crashed or hung)'
                                  ELSE ' | Lease expired (worker crashed or hung)' END
            WHERE status = 'processing' AND lease_expires_at < now()
            RETURNING id, picked_by, attempts
            """
        )
        return len(rows)