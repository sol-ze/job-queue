# AI Tool Usage

## Tools I Used

- **Perplexity Computer** (Claude Sonnet 4.6 + Opus 4.7) — step-by-step coaching pair.
- **VS Code** built-in editor, no inline Copilot — I wanted to read every line before saving.

## What Helped Most

1. **Boilerplate scaffolding.** Dockerfile, docker-compose with two workers, `schema.sql`, FastAPI route skeletons, Pydantic models, asyncpg pool wiring. Roughly 2-3x speedup on plumbing I've written before.
2. Discussing architecture decisions together. We worked through scenarios out loud — "what if two workers grab the same job?", "what if a worker crashes mid-handler?", "what if the same idempotency key is reused after cancel?" — and bounced trade-offs back and forth before writing any code. That what-if loop is what made each decision defensible.

## What I Had to Fix

1. **Linear backoff instead of exponential (concurrency-adjacent bug).** First retry implementation used `delay = 5 × attempts`. The brief literally says "exponential." I caught it on review and we replaced it with `BASE × FACTOR^(attempts-1)` capped at 600s with ±10% jitter. Without jitter, 100 jobs failing against a downed dependency would retry in synchronized waves — classic thundering herd.
2. **Sweeper incremented `attempts` on lease reclaim (concurrency bug).** The first sweeper draft did `attempts = attempts + 1` when reclaiming a `processing` job whose lease expired. Wrong: the *job* didn't fail, the *worker* crashed. Penalizing the job burns retry budget for infrastructure problems and would cause valid jobs to hit max_attempts after a few unrelated worker restarts. Removed the increment; sweeper now only resets `status → pending`, clears `picked_by` and `lease_expires_at`, and writes `last_error = "Lease expired (worker crashed or hung)"`.

3. Wrong constants and labels caught on review. Several values came back wrong on first pass and I had to fix them: backoff base/cap seconds didn't match the brief's expected scale, success-rate / health-stat phrasing didn't match the brief's vocabulary, and status names came through as running/succeeded instead of processing/completed.

## What AI Struggled With

- **Matching brief vocabulary literally.** It defaulted to `kind` instead of `type`, and `running`/`succeeded` instead of `processing`/`completed`. I had to force renames at every external boundary. AI optimizes for "Pythonic" or "common"; the brief is the spec.

- Trust requires verification. I couldn't take any output at face value — every step I ran the API from Postman, queried the DB in DBeaver, killed workers mid-batch, and watched the logs to confirm behavior actually matched what the AI claimed it built. Several of the bugs above only surfaced because I tested instead of trusting.
