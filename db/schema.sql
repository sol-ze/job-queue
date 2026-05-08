-- Job queue schema. Loaded once on first Postgres container start via docker-compose
-- mount to /docker-entrypoint-initdb.d/. Idempotent so re-running on a fresh volume is safe.

-- gen_random_uuid() is here
CREATE EXTENSION IF NOT EXISTS pgcrypto;

-- Status enum matches brief literally: scheduled, pending, processing, completed, failed, cancelled.
-- 'scheduled' = job created with available_at in the future (not yet eligible).
-- 'pending'   = eligible for pickup right now.
-- The claim query picks BOTH scheduled (whose time has come) and pending in one shot,
-- so a separate "promoter" loop is unnecessary.
DO $$ BEGIN
    CREATE TYPE job_status AS ENUM (
        'scheduled',
        'pending',
        'processing',
        'completed',
        'failed',
        'cancelled'
    );
EXCEPTION WHEN duplicate_object THEN NULL;
END $$;

CREATE TABLE IF NOT EXISTS jobs (
    id                  UUID            PRIMARY KEY DEFAULT gen_random_uuid(),

    -- Optional idempotency key supplied by the client. Two submits with the same key
    -- return the same job. Unique-when-present via the partial index below.
    idempotency_key     TEXT,

    -- Brief calls this "type". We use "type" at every external boundary (DB, API, JSON)
    -- and `job_type` in Python code (avoids shadowing the `type` builtin).
    type                TEXT            NOT NULL,
    payload             JSONB           NOT NULL DEFAULT '{}'::jsonb,

    -- Higher number = sooner. Smallint is plenty (-32k..32k); priorities live in 0..10 in practice.
    priority            SMALLINT        NOT NULL DEFAULT 0,

    status              job_status      NOT NULL DEFAULT 'pending',

    attempts            INT             NOT NULL DEFAULT 0,
    max_attempts        INT             NOT NULL DEFAULT 3,

    -- When the job becomes eligible for pickup. now() at insert. Backoff pushes it forward.
    -- A future value combined with status='scheduled' is what makes a job "scheduled" per brief.
    available_at        TIMESTAMPTZ     NOT NULL DEFAULT now(),

    -- Set when a worker leases the job. NULL otherwise. The lease sweeper resets stale leases.
    lease_expires_at    TIMESTAMPTZ,

    -- Identifier of the worker process that last claimed this row. Defaults to container
    -- hostname; overridable via WORKER_ID env. Lets you prove multi-worker is actually working
    -- with: SELECT picked_by, COUNT(*) FROM jobs GROUP BY picked_by;
    picked_by           TEXT,

    -- Truncated to ~2000 chars in code (avoid logging giant tracebacks into the DB).
    last_error          TEXT,

    -- Handler-produced output. Returned by GET /jobs/:id when status='completed'.
    result              JSONB,

    -- For batch jobs: 0-100 progress percentage. NULL for non-batch jobs.
    progress            SMALLINT        CHECK (progress IS NULL OR (progress BETWEEN 0 AND 100)),

    -- Planned delay (seconds) used the last time this row was scheduled for a retry.
    -- NULL on attempt 1. Persisted so the retry trail is queryable post-hoc.
    -- NUMERIC (not INT) because jitter produces fractional seconds.
    retry_delay_seconds NUMERIC,

    created_at          TIMESTAMPTZ     NOT NULL DEFAULT now(),
    updated_at          TIMESTAMPTZ     NOT NULL DEFAULT now(),
    -- Brief asks for this explicitly. Set on transition to 'completed'. NULL otherwise.
    completed_at        TIMESTAMPTZ,

    -- Sanity rails. Cheap to enforce, catches bugs early.
    CONSTRAINT jobs_attempts_nonneg     CHECK (attempts >= 0),
    CONSTRAINT jobs_max_attempts_pos    CHECK (max_attempts > 0),
    CONSTRAINT jobs_priority_range      CHECK (priority BETWEEN -100 AND 100)
);

-- The hot-path index. The worker's pickup query is:
--   SELECT ... FROM jobs
--   WHERE status IN ('pending','scheduled') AND available_at <= now()
--   ORDER BY priority DESC, available_at ASC
--   FOR UPDATE SKIP LOCKED LIMIT N;
--
-- Partial index covering BOTH eligible statuses. The status check inside the WHERE
-- expression keeps the index small while still serving both states in one scan.
CREATE INDEX IF NOT EXISTS jobs_pickup_idx
    ON jobs (status, priority DESC, available_at)
    WHERE status IN ('pending', 'scheduled');

-- Partial unique: idempotency_key is unique when set, free otherwise.
CREATE UNIQUE INDEX IF NOT EXISTS jobs_idempotency_key_uniq
    ON jobs (idempotency_key)
    WHERE idempotency_key IS NOT NULL;

-- For the lease sweeper (Step 14) to find stale leases efficiently.
CREATE INDEX IF NOT EXISTS jobs_lease_expires_idx
    ON jobs (lease_expires_at)
    WHERE status = 'processing' AND lease_expires_at IS NOT NULL;

-- Auto-update updated_at on every row update.
CREATE OR REPLACE FUNCTION jobs_set_updated_at()
RETURNS TRIGGER AS $$
BEGIN
    NEW.updated_at = now();
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS jobs_set_updated_at ON jobs;
CREATE TRIGGER jobs_set_updated_at
    BEFORE UPDATE ON jobs
    FOR EACH ROW
    EXECUTE FUNCTION jobs_set_updated_at();