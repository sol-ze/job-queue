"""Worker entrypoint. Polls the DB, dispatches to handlers, manages lease + retry state.
Run as a separate process via `python -m job_queue.worker` or the docker-compose worker service.
"""
from __future__ import annotations

import asyncio
import json
import signal
import uuid
from typing import Any

import structlog

from job_queue.backoff import compute_delay_seconds
from job_queue.config import get_settings
from job_queue.db import close_pool, init_pool
from job_queue.handlers import PermanentError, TransientError, get_handler
from job_queue.logging_config import configure_logging
from job_queue.worker_repo import (
    claim_jobs,
    mark_completed,
    mark_failed_terminal,
    reclaim_expired_leases,
    reschedule_for_retry,
)

log = structlog.get_logger()


def _backoff_seconds(attempts: int) -> float:
    s = get_settings()
    return compute_delay_seconds(
        attempts=attempts,
        base_seconds=s.backoff_base_seconds,
        factor=s.backoff_factor,
        cap_seconds=s.backoff_cap_seconds,
        jitter_ratio=s.backoff_jitter_ratio,
    )


async def _invoke_handler(handler, job_type: str, job_id, payload: dict[str, Any]) -> Any:
    """Invoke the handler with an enforced wall-clock timeout.

    The lease in the DB protects us from a dead worker (sweeper reclaims the row).
    This timeout protects us from a *live* worker stuck in a hung handler — we'd never
    free the slot otherwise. Treated as transient so existing retry/backoff handles it.
    """
    s = get_settings()
    timeout = s.job_handler_timeout_seconds

    async def _call():
        if job_type == "batch":
            return await handler.execute_with_context(job_id=job_id, payload=payload)
        return await handler.execute(payload)

    try:
        return await asyncio.wait_for(_call(), timeout=timeout)
    except asyncio.TimeoutError as exc:
        raise TransientError(
            f"Handler exceeded timeout of {timeout}s"
        ) from exc


async def _execute_one(row: dict[str, Any]) -> None:
    """Run a single claimed job. Updates status to completed / failed / pending (retry)."""
    job_id = row["id"]
    job_type = row["type"]
    payload = row["payload"]
    if isinstance(payload, str):
        payload = json.loads(payload)
    attempts = row["attempts"]
    max_attempts = row["max_attempts"]

    # Per-job correlation ID. Fresh per claim — every log line for this job carries it.
    request_id = str(uuid.uuid4())
    structlog.contextvars.bind_contextvars(
        request_id=request_id,
        job_id=str(job_id),
        type=job_type,
        attempt=attempts,
        max_attempts=max_attempts,
    )

    try:
        handler = get_handler(job_type)
        if handler is None:
            log.error("no_handler")
            await mark_failed_terminal(job_id, f"No handler registered for type '{job_type}'")
            return

        log.info("job_started")
        try:
            result = await _invoke_handler(handler, job_type, job_id, payload)
        except PermanentError as exc:
            log.error("job_failed_permanent", error=str(exc))
            await mark_failed_terminal(job_id, str(exc))
            return
        except TransientError as exc:
            if attempts >= max_attempts:
                log.error("job_failed_terminal", error=str(exc))
                await mark_failed_terminal(job_id, str(exc))
            else:
                delay = _backoff_seconds(attempts)
                log.warning("job_failed_retrying", error=str(exc), retry_in_seconds=delay)
                await reschedule_for_retry(job_id, error=str(exc), delay_seconds=delay)
            return
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}"
            if attempts >= max_attempts:
                log.error("job_failed_terminal", error=err)
                await mark_failed_terminal(job_id, err)
            else:
                delay = _backoff_seconds(attempts)
                log.warning("job_failed_retrying", error=err, retry_in_seconds=delay)
                await reschedule_for_retry(job_id, error=err, delay_seconds=delay)
            return

        log.info("job_completed")
        await mark_completed(job_id, result)
    finally:
        # Don't leak this job's context into the next claim or the sweeper.
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(worker_id=get_settings().worker_id)


async def _lease_sweeper(shutdown: asyncio.Event, interval_seconds: float) -> None:
    """Periodically reclaim jobs whose worker died mid-flight.

    Runs in every worker process — the SQL is race-safe (WHERE status='processing'
    only flips a row once across N concurrent sweeps). No leader election needed.

    First sweep waits one full interval to avoid hammering the DB at startup.
    """
    while not shutdown.is_set():
        try:
            await asyncio.wait_for(shutdown.wait(), timeout=interval_seconds)
            return  # shutdown fired during wait
        except asyncio.TimeoutError:
            pass

        try:
            n = await reclaim_expired_leases()
            if n > 0:
                log.warning("lease_sweep_reclaimed", count=n)
            else:
                log.debug("lease_sweep_clean")
        except Exception as exc:  # noqa: BLE001 — sweeper must never die
            log.error("lease_sweep_failed", error=str(exc))


async def _run_loop(shutdown: asyncio.Event) -> None:
    s = get_settings()
    sem = asyncio.Semaphore(s.worker_concurrency)
    in_flight: set[asyncio.Task] = set()

    async def _spawn(row: dict[str, Any]) -> None:
        async with sem:
            try:
                await _execute_one(row)
            except Exception as exc:  # noqa: BLE001
                log.error("worker_uncaught", error=str(exc), exc_info=True)

    structlog.contextvars.bind_contextvars(worker_id=s.worker_id)

    log.info(
        "worker_started",
        concurrency=s.worker_concurrency,
        poll_seconds=s.worker_poll_interval_seconds,
        lease_sweep_seconds=s.lease_sweep_interval_seconds,
        handler_timeout_seconds=s.job_handler_timeout_seconds,
    )

    sweeper_task = asyncio.create_task(
        _lease_sweeper(shutdown, s.lease_sweep_interval_seconds)
    )

    while not shutdown.is_set():
        try:
            rows = await claim_jobs(
                batch_size=s.worker_concurrency,
                lease_seconds=s.worker_lease_seconds,
                worker_id=s.worker_id,
            )
        except Exception as exc:  # noqa: BLE001
            log.error("claim_failed", error=str(exc))
            await asyncio.sleep(s.worker_poll_interval_seconds * 2)
            continue

        for row in rows:
            task = asyncio.create_task(_spawn(dict(row)))
            in_flight.add(task)
            task.add_done_callback(in_flight.discard)

        if len(rows) < s.worker_concurrency:
            try:
                await asyncio.wait_for(shutdown.wait(), timeout=s.worker_poll_interval_seconds)
            except asyncio.TimeoutError:
                pass

    log.info("worker_draining", in_flight=len(in_flight))
    if in_flight:
        await asyncio.gather(*in_flight, return_exceptions=True)
    await sweeper_task
    log.info("worker_stopped")


async def main() -> None:
    configure_logging()
    await init_pool()
    shutdown = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, shutdown.set)
        except NotImplementedError:
            signal.signal(sig, lambda *_: shutdown.set())

    try:
        await _run_loop(shutdown)
    finally:
        await close_pool()


if __name__ == "__main__":
    asyncio.run(main())