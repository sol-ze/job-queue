# Job Queue

Distributed background job processing system. Take-home assignment.

**Stack:** Python 3.13 · FastAPI · asyncpg · Postgres 16 · Docker Compose · structlog

---

## How to run the project

Prerequisites: Docker Desktop running.

```bash
docker compose up -d --build
```

Four services come up:

- `db` — Postgres 16, port `5432`, schema auto-loaded from `db/schema.sql`
- `api` — FastAPI on port `8000`
- `worker` — runs as `worker-1`
- `worker-2` — second worker process, runs as `worker-2`

Tear down (and wipe the DB) with `docker compose down -v`.

## How to run tests

Tests run on the host (not in Docker). They spin up an ephemeral Postgres via `testcontainers`, so the only prerequisites are Python 3.13 + [`uv`](https://docs.astral.sh/uv/) + a running Docker daemon.

```bash
uv sync --group dev
uv run pytest -v
```

25 tests across the six brief-mandated scenarios (submission, completion, failure/retry, cancellation, idempotency, priority). Each test runs against a real Postgres container with the production schema.

## How to submit a test job

Health check first:

```bash
curl http://localhost:8000/health
```

Submit:

```bash
curl -X POST http://localhost:8000/jobs \
  -H "Content-Type: application/json" \
  -d '{"type":"email","payload":{"to":"sol@example.com","subject":"Hi"}}'
```

Response (201):

```json
{
  "id": "9a02b749-a76b-4263-bd36-087ad9185ffe",
  "type": "email",
  "status": "pending",
  "priority": 0,
  "attempts": 0,
  "max_attempts": 3,
  "available_at": "2026-05-09T10:00:00Z",
  "payload": { "to": "sol@example.com", "subject": "Hi" },
  "created_at": "2026-05-09T10:00:00Z"
}
```

Watch it execute:

```bash
curl http://localhost:8000/jobs/<id>
```

Status will move `pending` → `processing` → `completed` within ~3 seconds.

A higher-priority job:

```bash
curl -X POST http://localhost:8000/jobs \
  -H "Content-Type: application/json" \
  -d '{"type":"email","payload":{"to":"vip@example.com"},"priority":10}'
```

A scheduled job (runs in 5 minutes):

```bash
curl -X POST http://localhost:8000/jobs \
  -H "Content-Type: application/json" \
  -d '{"type":"email","payload":{"to":"a@b.c"},"available_at":"2026-05-09T10:30:00Z"}'
```


## API Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/jobs` | Submit a new job |
| `GET` | `/jobs/:id` | Fetch one job (status, payload, result, error) |
| `GET` | `/jobs?status=&type=&limit=&cursor=` | List jobs, newest first, keyset paginated |
| `POST` | `/jobs/:id/cancel` | Cancel a pending/scheduled job |
| `POST` | `/jobs/:id/retry` | Retry a failed job (resets attempts) |
| `GET` | `/health` | DB reachability + queue stats |
| `GET` | `/` | Service banner |

POST is used for cancel/retry (not PATCH/PUT) because they're commands, not partial state edits — see DECISIONS.md.

---

## Job Types

| Type | Behavior | Result |
|---|---|---|
| `email` | Sleep 1–3s, always succeeds | `{ sent_to, message_id, subject }` |
| `webhook` | Sleep 1–2s, 80% success / 20% fail (drives retry demo) | `{ url, status_code }` |
| `report` | Sleep 3–5s, always succeeds | `{ report_type, output_url }` |
| `batch` | Process N items, ~0.1–0.3s each, 10% per-item fail | `{ total, succeeded, failed, failed_ids }` |

Batch jobs update the `progress` field 0→100 as items complete. Watch live with repeated `GET /jobs/:id`.

---

## Job Status

The brief lists six statuses; we model them with **five DB enum values** plus a derivation:

| Brief term | Our model | Notes |
|---|---|---|
| `scheduled` | Distinct enum value, set on insert when `available_at > now()` | Brief lists `scheduled` as a status — modeled as one. Worker claims `pending` and `scheduled` together once `available_at <= now()`. |
| `pending` | `pending` | Eligible for pickup |
| `processing` | `processing` | Worker holds an active lease |
| `completed` | `completed` | Final, success |
| `failed` | `failed` | Final, exhausted retries |
| `cancelled` | `cancelled` | Final, user-cancelled |

The `/health` queue stats break out `scheduled` separately so it's queryable.

---

## Brief architecture overview

```
┌────────────┐         ┌─────────┐         ┌───────────────────┐
│   Client   │────────▶│   API   │────────▶│   Postgres        │
└────────────┘         │ FastAPI │         │   jobs table      │
                       └─────────┘         │  (queue + state)  │
                                           └────────┬──────────┘
                                                    │
                                  ┌─────────────────┴──────────────────┐
                                  │                                    │
                            ┌─────────┐                          ┌─────────┐
                            │worker-1 │  (concurrency=4)         │worker-2 │
                            │ poll +  │                          │ poll +  │
                            │ sweep   │                          │ sweep   │
                            └─────────┘                          └─────────┘
```

**Queue technology:** Postgres itself, via `FOR UPDATE SKIP LOCKED`. No Redis, no RabbitMQ. See DECISIONS.md for trade-off rationale.

**Multi-worker:** Two worker processes by default. Each runs 4 concurrent jobs. Both poll the same table; `SKIP LOCKED` prevents double-pickup.

**Crash recovery:** Each worker also runs a 30s lease sweeper that reclaims any `processing` row whose `lease_expires_at < now()` — the original worker crashed or hung. `attempts` is not incremented (the lost attempt was already counted).

---

## Critical Implementation Details 

### 1. Job pickup — preventing duplicates
Single SQL statement using `FOR UPDATE SKIP LOCKED` inside `WITH picked AS (SELECT ... LIMIT N)`. Atomic, race-safe across N workers, no Redis needed. See `worker_repo.claim_jobs`.

### 2. Worker crash recovery
Lease-based. Worker stamps `lease_expires_at = now() + 60s` on claim. A 30s sweeper coroutine inside every worker resets stale leases back to `pending`. Race-safe via `WHERE status='processing'` (only the first sweep flips a row).

### 3. Retry with exponential backoff
Defaults match the brief literally: 30s, 60s, 120s for attempts 2/3/4 (factor 2.0, ±10% jitter, 600s cap). Override for fast demos: `BACKOFF_BASE_SECONDS=3 BACKOFF_FACTOR=2.24` → 3/7/15s. The chosen delay is persisted to `retry_delay_seconds` for queryable audit.

### 4. Priority queue
`ORDER BY priority DESC, available_at ASC` in the pickup query. Backed by the `jobs_pickup_idx` partial index.

### 5. Scheduled jobs
On insert, jobs with `available_at > now()` land as `status='scheduled'`; immediate jobs land as `pending`. Workers claim both states via `WHERE status IN ('pending','scheduled') AND available_at <= now()`, so a scheduled job becomes pickable the moment its time passes — no transition step needed.
### 6. Idempotency
Partial unique index on `idempotency_key`. The `INSERT ... ON CONFLICT DO UPDATE SET type=EXCLUDED.type RETURNING ...` returns the existing row on collision in one round trip.

---

## Configuration

All via env vars. See `src/job_queue/config.py` for full list and defaults.

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | (required) | Postgres DSN |
| `WORKER_ID` | container hostname | Logical worker name (logs, picked_by) |
| `WORKER_CONCURRENCY` | 4 | Parallel jobs per worker process |
| `WORKER_LEASE_SECONDS` | 60 | Time before a stuck job is reclaimable |
| `LEASE_SWEEP_INTERVAL_SECONDS` | 30 | How often to scan for expired leases |
| `BACKOFF_BASE_SECONDS` | 30 | Attempt-2 retry delay |
| `BACKOFF_FACTOR` | 2.0 | Multiplier per attempt |
| `BACKOFF_CAP_SECONDS` | 600 | Max delay |
| `BACKOFF_JITTER_RATIO` | 0.10 | ±% randomness |

---

## Operations

### Inspect the queue
```sql
SELECT status, COUNT(*) FROM jobs GROUP BY status;

-- Verify multi-worker is balancing
SELECT picked_by, COUNT(*) FROM jobs WHERE picked_by IS NOT NULL GROUP BY picked_by;

-- Retry trail
SELECT id, attempts, status, retry_delay_seconds, last_error
FROM jobs WHERE attempts > 1 ORDER BY updated_at DESC LIMIT 20;
```

### Scale workers
Add another `worker-N` block in `docker-compose.yml`, or run `docker compose up -d --scale worker=4` (set `WORKER_ID` to use the container hostname for unique IDs in that case).

### Demo crash recovery
1. Submit a long batch (30 items)
2. `docker compose kill worker` while it's processing
3. ~90s later (lease 60s + sweep 30s) the surviving worker picks it up
4. Final row shows `last_error = "Lease expired (worker crashed or hung)"`

---

## Project Layout

```
src/job_queue/
├── main.py              # FastAPI app + lifespan + /health
├── routes_jobs.py       # /jobs endpoints
├── models.py            # Pydantic DTOs + JobStatus enum
├── jobs_repo.py         # API-side data access
├── worker.py            # Worker entrypoint, loop, sweeper
├── worker_repo.py       # Worker-side data access (claim/complete/fail/sweep)
├── handlers/
│   ├── base.py          # JobHandler protocol + Transient/Permanent errors
│   ├── email_handler.py
│   ├── webhook_handler.py
│   ├── report_handler.py
│   └── batch_handler.py
├── backoff.py           # Pure function: compute_delay_seconds
├── config.py            # Pydantic Settings (env-driven)
├── db.py                # asyncpg pool + connection() context manager
├── errors.py            # ApiError + central handlers
└── logging_config.py    # structlog wiring
db/
└── schema.sql           # Loaded by Postgres on first start
tests/
├── conftest.py              
├── test_cancellation.py       
├── test_completion.py            
├── test_failure_retry.py         
├── test_idempotency.py      
├── test_priority.py   
└── test_submission.py

```

---

## Documents

- **DECISIONS.md** — every non-trivial architectural decision and why
- **AI_USAGE.md** — how AI was used 


## Dead-letter queue

Jobs that exhaust `max_attempts` (default 3) move to `status='failed'` with the
final error stored in `last_error` and `attempts` capped. The `failed` status
**is** the dead-letter queue — there is no separate table or status for poison
messages.

To inspect dead-lettered jobs:

```bash
GET /jobs?status=failed
```

To re-queue a single dead-lettered job after fixing the root cause:

```bash
POST /jobs/:id/retry
```

This sets the row back to `status='pending'`, `attempts=0`, and clears
`last_error`. The worker will pick it up on the next poll.

Why one status instead of two: a separate `dead_letter` enum value would
require the same query and the same retry endpoint to operate on it. The
column already tells you why — `last_error` plus `attempts >= max_attempts`
is the unambiguous signal.