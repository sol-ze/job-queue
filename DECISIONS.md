# Design Decisions

## 1. Job Pickup Strategy

**Approach chosen:** Postgres as-a-queue `SELECT ... FOR UPDATE SKIP LOCKED` inside a CTE, combined with a partial pickup index. One SQL statement per claim, no application-level coordination.

```sql
WITH picked AS (
  SELECT id FROM jobs
  WHERE status IN ('pending', 'scheduled')
    AND available_at <= now()
  ORDER BY priority DESC, available_at ASC
  FOR UPDATE SKIP LOCKED
  LIMIT $1
)
UPDATE jobs SET status='processing', picked_by=$2, lease_expires_at=now() + $3
WHERE id IN (SELECT id FROM picked)
RETURNING *;
```

**Why:** `SKIP LOCKED` (Postgres 9.5+) is the same primitive Sidekiq Pro, Oban (Elixir), and `delayed_job`'s successors use. N workers run the same query concurrently with no application-level locks, no advisory locks, no leader election, and no double-claims. Empirically verified: 30 jobs across 2 workers split 14/16 with zero duplicates.

**Trade-offs:** Postgres caps out around ~10k jobs/sec on commodity hardware — three orders of magnitude of headroom for this assignment. In exchange, we get one source of truth (no dual-write between Redis and a state DB), one container to back up, and the simplest possible operational story.

---

## 2. Worker Crash Recovery

**Approach chosen:** Lease-based recovery with a sweeper coroutine in every worker process.

On claim, the worker stamps `lease_expires_at = now() + 60s` on the row. Every 30s, each worker runs:

```sql
UPDATE jobs SET status='pending', picked_by=NULL,
       last_error='Lease expired (worker crashed or hung)'
WHERE status='processing' AND lease_expires_at < now();
```

The query is race-safe: two sweepers attempting to reclaim the same row can't both succeed because the second one's `WHERE status='processing'` no longer matches.

**Why:** Heartbeats require workers to phone home periodically — that adds DB write load and introduces a second failure mode (what if the heartbeat itself fails?). Leases are pull-based: any healthy worker can recover any other worker's stuck jobs. No leader election, no central coordinator, no extra moving parts.

Critically, the sweeper does **not** increment `attempts`. The job didn't fail — the worker did. Penalizing the job for infrastructure problems would burn through retry budget unfairly.

**What happens if worker crashes mid-job:**

1. Worker-1 claims job at T+0, writes `lease_expires_at = T+60s`, starts processing
2. Worker-1 crashes at T+15s (SIGKILL, OOM, network partition). Row stays `processing` with stale lease
3. At T+60s the lease has expired but the row is still `processing` — invisible to normal claims
4. At T+90s (next sweeper tick on worker-2), the sweeper finds the row, flips it back to `pending`, clears `picked_by`, sets `last_error`
5. Worker-2's next poll picks it up and retries. `attempts` is unchanged (the lost attempt was already counted on the original claim)

For graceful shutdown (SIGTERM, e.g., from `docker compose stop`), recovery is faster: the worker drains in-flight jobs to completion before exiting, so no lease ever expires.

---

## 3. Priority Queue Implementation

**Approach chosen:** Integer `priority` column, descending in the pickup `ORDER BY`, with `available_at` ASC as the tiebreaker. Backed by a partial index that covers exactly the rows the pickup query touches:

```sql
CREATE INDEX jobs_pickup_idx
  ON jobs (priority DESC, available_at ASC)
  WHERE status IN ('pending', 'scheduled');
```

**Why:** A single `ORDER BY priority DESC, available_at ASC` clause gets us all four required behaviors in one query: high-priority beats low, FIFO tiebreaker among equal priorities, scheduled jobs respect their `available_at`, and starvation is prevented by the FIFO rule (an old high-priority job will always beat a fresh low-priority one). The partial index keeps pickup O(log n) on the live working set, not the entire jobs table — completed and failed jobs never touch the index. Anything more elaborate (weighted fair queueing, priority aging, per-tenant fairness) is a research project — integer priority handles 99% of real systems.

---

## 4. Retry Backoff Strategy

**Approach chosen:** Exponential backoff with multiplicative jitter and a hard cap, all env-configurable. Pure function in `backoff.py` so it's unit-testable without spinning up a worker.

```
delay = min(BASE × FACTOR^(attempts - 1), CAP) × (1 ± JITTER)
```

**Timing:** Defaults match the requirements literally — `BASE=30s`, `FACTOR=2.0`, `JITTER=0.10`, `CAP=600s`. That gives:

| Attempt → next | Delay (no jitter) | Delay range (±10%) |
|---|---|---|
| 1 → 2 | 30s | 27–33s |
| 2 → 3 | 60s | 54–66s |
| 3 → 4 | 120s | 108–132s |
| 4 → 5 | 240s | 216–264s |
| 5 → 6 | 480s | 432–528s |
| 6 → 7 | 600s (capped) | 540–660s |

The chosen delay is persisted to `retry_delay_seconds` on the row so operators can audit "why did this retry in 45s instead of 30?". Jitter prevents thundering herd: if 100 jobs all hit a downed external API at the same moment, exact-exponential retries them in 100-job bursts; ±10% spread reshapes that into a smear.

For demos and tests, the same env vars override the defaults — tests use `BASE=0.1, CAP=1.0, JITTER=0.0` to get deterministic millisecond delays.

---

## 5. One Thing I Would Do Differently With More Time

**Honest answer: integration tests for the multi-worker race scenarios.**

The 25 unit/integration tests cover the single-worker behaviors mandated by the brief (submission, completion, failure/retry, cancellation, idempotency, priority). I verified the multi-worker safety properties — `SKIP LOCKED` preventing double-claims, lease recovery after a crash, graceful shutdown — by hand: spinning up two workers, killing one mid-batch with `docker compose kill`, and reading the resulting DB state in DBeaver. That's reproducible and I have the proof, but it's not green-bar CI.

With another half day I'd:

1. Spin up two worker processes inside the test fixture (subprocess + signal handling) and assert that across N submitted jobs, each is claimed exactly once
2. Add a chaos test: kill one worker mid-job, assert the other reclaims it after the lease expires, assert `attempts` is unchanged, assert the job eventually completes
3. Add a SIGTERM drain test: submit a slow batch, send SIGTERM, assert the job completes before the worker exits, assert exit code 0
4. Add a security layer. The requirements didn't mandate it, but a queue accepting arbitrary JSON from unauthenticated clients is the kind of thing that ends up on a postmortem. Specifically: authentication (API keys on write endpoints — POST /jobs, cancel, retry — verified in a dependency, with the key hashed in storage), rate limiting (slowapi keyed on the API key, falling back to client IP — protects both the DB and downstream handlers from a single noisy tenant), request-size limits (1 MB cap as a Starlette middleware, with the hard limit at the reverse proxy via nginx client_max_body_size), CORS (locked-down allow_origins list — currently open because there's no browser client, but a * default is the wrong shape to ship), and TLS (terminated at the reverse proxy in production, never at the app — the Dockerfile assumes HTTP and that's correct for the container, not for the edge).


A couple of smaller things I'd also revisit: a `metrics` endpoint with Prometheus-style counters, request ID propagation via `X-Request-ID` end-to-end (currently API-only — worker generates its own per-job ID, doesn't carry the originating request's ID forward), and a `mypy --strict` pass to catch any remaining `Any` leakage in handler signatures.


# Further Decisions 

## 1. Idempotency via unique partial index

**Decision:** `idempotency_key` is optional. When present, `(idempotency_key)` has a UNIQUE constraint scoped to non-cancelled jobs. Re-POSTing returns the existing job with 200 instead of creating a duplicate with 201.

**Rationale:** Idempotency is a client-driven contract: the client supplies a key, the server promises "same key = same job." Scoping to non-cancelled means a cancelled job's key can be reused — cancellation is a tombstone, not a soft delete that haunts the next retry. Returning 200 (not 201) on dedup lets clients distinguish "I created this" from "you already had this."

---

## 2. Multi-worker by default

**Decision:** docker-compose ships two worker services: `worker` (WORKER_ID=worker-1) and `worker-2`.

**Rationale:** Single-worker deployments hide concurrency bugs. Two workers by default force correctness and make the `SKIP LOCKED` proof trivial to demonstrate. The `picked_by` column makes ownership visible: `SELECT picked_by, COUNT(*) FROM jobs GROUP BY picked_by` shows the split.
---

## 3. POST for cancel/retry, not PATCH

**Decision:** `POST /jobs/:id/cancel` and `POST /jobs/:id/retry`.

**Rationale:** Cancel/retry are commands (verbs), not partial state edits (nouns). PATCH says "merge this field"; the operation here is "transition this job through the state machine." 409 Conflict on illegal transitions (e.g., cancel a `completed` job) — not 400 (malformed) and not 422 (validation). 409 is the right code for "request well-formed but state forbids it."

---

## 4. Handler timeout enforcement

**Decision:** Every handler call is wrapped in `asyncio.wait_for(..., timeout=JOB_HANDLER_TIMEOUT_SECONDS)` (default 300s). Timeout raises `TransientError`, which feeds into the existing retry/backoff path.

**Rationale:** The lease alone protects against a *dead* worker — the sweeper reclaims the row. But a *live* worker stuck in a hung handler would never free the slot. The wall-clock timeout is the second layer. Treating timeout as transient (not permanent) is correct: a slow downstream might be slow *now* but fine on retry.

---

## 5. Dead-letter queue is the `failed` status

**Decision:** No separate DLQ table or status. Jobs that exhaust `max_attempts` move to `status='failed'` with `last_error` set. Operators query `GET /jobs?status=failed` to inspect; `POST /jobs/:id/retry` re-queues a single job after fixing the root cause.

**Rationale:** A separate `dead_letter` enum value would require the same query and the same retry endpoint to operate on it. The column already tells you *why* — `last_error` plus `attempts >= max_attempts` is the unambiguous signal. Adding a second status would be a rename, not a behavior change.

---

## 6. asyncpg with raw parameterized SQL — no ORM

**Decision:** No SQLAlchemy, Tortoise, or Piccolo.

**Rationale:** The interesting code in this service is the SQL itself: `FOR UPDATE SKIP LOCKED`, partial indexes, `RETURNING *`. An ORM hides these and forces escape hatches anyway. asyncpg is the fastest Postgres driver for Python and uses native parameterized queries (`$1`, `$2`) — no string interpolation, no injection risk. Schema is mounted as `schema.sql` to the Postgres container; for a 50-line schema with no production data, Alembic is overkill.

**Trade-off accepted:** No compile-time type safety on query results. Mitigated by Pydantic models at the API boundary and explicit dict shapes inside the worker.

---

## 7. Central `ApiError` + exception handler

**Decision:** All API errors raise `ApiError(status, code, message)`. A FastAPI exception handler converts to a flat JSON shape `{code, message, details}`.

**Rationale:** Without this, every route handler ends up with ad-hoc `raise HTTPException(404, ...)` — verbose and inconsistent (different code strings, different shapes). One handler = one error shape = one place to add request_id, structured logging, etc.

---

## 8. Pydantic v2 with `extra="forbid"` on input models

**Decision:** Job creation rejects unknown fields with 422.

**Rationale:** Default Pydantic silently drops unknown fields, hiding typos. A client sending `{"typ": "email"}` would correctly 422 (missing `type`), but `{"type": "email", "priorty": 5}` would silently default `priority` to 0 — a subtle bug. `extra="forbid"` makes both errors loud. Cost: rejecting forward-compatible payloads, fine for a v1 API.


