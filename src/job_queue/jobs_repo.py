"""Data access for the jobs table. Pure SQL via asyncpg — no ORM.
All queries are parameterized; never string-interpolate user input.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any
from uuid import UUID

import asyncpg

from job_queue.db import connection
from job_queue.models import JobResponse, JobStatus


# Column list shared by SELECT and INSERT/UPDATE RETURNING clauses.
# Order matches _row_to_response — keep them in sync.
_JOB_COLUMNS = """
    id, idempotency_key, type, payload, priority, status,
    attempts, max_attempts, available_at, lease_expires_at,
    last_error, result, progress, retry_delay_seconds,
    picked_by, created_at, updated_at, completed_at
"""


def _row_to_response(row: asyncpg.Record) -> JobResponse:
    return JobResponse(
        id=row["id"],
        type=row["type"],
        status=JobStatus(row["status"]),
        priority=row["priority"],
        attempts=row["attempts"],
        max_attempts=row["max_attempts"],
        available_at=row["available_at"],
        payload=json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"],
        progress=row["progress"],
        last_error=row["last_error"],
        result=json.loads(row["result"]) if row["result"] else None,
        retry_delay_seconds=(
            float(row["retry_delay_seconds"])
            if row["retry_delay_seconds"] is not None
            else None
        ),
        picked_by=row["picked_by"],
        lease_expires_at=row["lease_expires_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        completed_at=row["completed_at"],
    )


async def create_job(
    *,
    job_type: str,
    payload: dict[str, Any],
    priority: int,
    max_attempts: int,
    idempotency_key: str | None,
    available_at: datetime | None = None,
) -> JobResponse:
    """Insert a new job. If idempotency_key collides, return the existing row instead.

    Status is decided here (not in the DB default):
      - available_at in the future → status='scheduled'
      - otherwise                  → status='pending' (DB default, eligible immediately)

    Brief lists 'scheduled' as a real status. The claim query treats both as
    eligible when available_at <= now(), so 'scheduled' transitions directly to
    'processing' the moment its time comes — no separate promoter loop.

    Idempotency note: ON CONFLICT DO UPDATE SET type=EXCLUDED.type is a trick to
    get RETURNING to fire on conflict (Postgres only RETURNs from rows actually
    written). The added WHERE makes it a no-op when the type matches — preventing
    cross-type collisions from silently mutating the existing row.
    """
    # Decide effective status based on available_at. If unset, use now() so the
    # job is immediately eligible (pending). If set in the past, also pending —
    # we don't reject "schedule in the past" because clock skew makes it noisy.
    now = datetime.now(timezone.utc)
    effective_at = available_at if available_at is not None else now
    initial_status = "scheduled" if effective_at > now else "pending"

    async with connection() as conn:
        row = await conn.fetchrow(
            f"""
            INSERT INTO jobs (type, payload, priority, max_attempts,
                              idempotency_key, available_at, status)
            VALUES ($1, $2::jsonb, $3, $4, $5, $6, $7::job_status)
            ON CONFLICT (idempotency_key) WHERE idempotency_key IS NOT NULL
            DO UPDATE SET type = EXCLUDED.type
            WHERE jobs.type = EXCLUDED.type
            RETURNING {_JOB_COLUMNS}
            """,
            job_type,
            json.dumps(payload),
            priority,
            max_attempts,
            idempotency_key,
            effective_at,
            initial_status,
        )

        # If the WHERE on the conflict clause failed (different type, same key),
        # nothing was written and RETURNING is empty. Fetch the existing row so
        # the client gets a deterministic response — the brief's idempotency
        # contract says "same key = same job", which we honor by returning what's
        # already there. (Returning a 409 instead would also be defensible.)
        if row is None and idempotency_key is not None:
            row = await conn.fetchrow(
                f"SELECT {_JOB_COLUMNS} FROM jobs WHERE idempotency_key = $1",
                idempotency_key,
            )

        assert row is not None
        return _row_to_response(row)


async def get_job(job_id: UUID) -> JobResponse | None:
    async with connection() as conn:
        row = await conn.fetchrow(
            f"SELECT {_JOB_COLUMNS} FROM jobs WHERE id = $1",
            job_id,
        )
        return _row_to_response(row) if row else None


async def list_jobs(
    *,
    status: JobStatus | None,
    job_type: str | None,
    limit: int,
    cursor: datetime | None,
) -> list[JobResponse]:
    """List jobs, newest first. `cursor` is the created_at of the last seen row."""
    where: list[str] = []
    args: list[Any] = []
    if status is not None:
        args.append(status.value)
        where.append(f"status = ${len(args)}")
    if job_type is not None:
        args.append(job_type)
        where.append(f"type = ${len(args)}")
    if cursor is not None:
        args.append(cursor)
        where.append(f"created_at < ${len(args)}")

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    args.append(limit)
    limit_placeholder = f"${len(args)}"

    async with connection() as conn:
        rows = await conn.fetch(
            f"""
            SELECT {_JOB_COLUMNS}
            FROM jobs
            {where_sql}
            ORDER BY created_at DESC
            LIMIT {limit_placeholder}
            """,
            *args,
        )
        return [_row_to_response(r) for r in rows]


# ────────────────────────────────────────────────────────────────────────────
# State transitions exposed to the API layer (cancel, retry).
# Each one is a single atomic UPDATE — the WHERE clause enforces the legal
# starting state, so concurrent worker activity can't slip a transition past us.
# Returns the updated row on success, or None if the precondition failed.
# ────────────────────────────────────────────────────────────────────────────


async def cancel_job(job_id: UUID) -> JobResponse | None:
    """Brief: 'Cancel a pending/scheduled job.'

    Both 'pending' and 'scheduled' are cancellable. If a worker already claimed
    it (status='processing'), or it's terminal (completed/failed/cancelled),
    the WHERE fails and we return None → API layer raises 409.
    """
    async with connection() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE jobs
            SET status = 'cancelled',
                lease_expires_at = NULL
            WHERE id = $1 AND status IN ('pending', 'scheduled')
            RETURNING {_JOB_COLUMNS}
            """,
            job_id,
        )
        return _row_to_response(row) if row else None


async def retry_job(job_id: UUID) -> JobResponse | None:
    """Brief: 'Retry a failed job.' Resets attempts to 0 and clears last_error so the
    job behaves like a fresh submit. retry_delay_seconds left intact as audit history.
    """
    async with connection() as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE jobs
            SET status = 'pending',
                attempts = 0,
                last_error = NULL,
                available_at = now()
            WHERE id = $1 AND status = 'failed'
            RETURNING {_JOB_COLUMNS}
            """,
            job_id,
        )
        return _row_to_response(row) if row else None


async def job_exists(job_id: UUID) -> bool:
    """Helper: did the row exist at all? Lets the API distinguish 404 from 409."""
    async with connection() as conn:
        val = await conn.fetchval("SELECT 1 FROM jobs WHERE id = $1", job_id)
        return val is not None


async def queue_stats() -> dict[str, Any]:
    """Snapshot for /health. One round trip; cheap because the pickup index covers
    the status filter and we aggregate server-side.
    """
    async with connection() as conn:
        rows = await conn.fetch(
            "SELECT status, COUNT(*)::int AS n FROM jobs GROUP BY status"
        )
        counts = {r["status"]: r["n"] for r in rows}

        # Oldest eligible (pending or scheduled with available_at <= now()) job age —
        # the canonical queue-health metric. NULL when queue is empty.
        oldest_age = await conn.fetchval(
            """
            SELECT EXTRACT(EPOCH FROM (now() - MIN(available_at)))::float
            FROM jobs
            WHERE status IN ('pending', 'scheduled') AND available_at <= now()
            """
        )

        # Workers active in the last 5 minutes (any UPDATE activity).
        workers = await conn.fetch(
            """
            SELECT DISTINCT picked_by
            FROM jobs
            WHERE picked_by IS NOT NULL AND updated_at > now() - interval '5 minutes'
            ORDER BY picked_by
            """
        )

    return {
        "scheduled": counts.get("scheduled", 0),
        "pending": counts.get("pending", 0),
        "processing": counts.get("processing", 0),
        "completed": counts.get("completed", 0),
        "failed": counts.get("failed", 0),
        "cancelled": counts.get("cancelled", 0),
        "oldest_pending_age_seconds": oldest_age,
        "workers_seen_recently": [r["picked_by"] for r in workers],
    }