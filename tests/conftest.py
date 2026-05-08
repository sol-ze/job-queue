"""Pytest fixtures for the job-queue test suite.

Strategy:
  - testcontainers spins up a fresh Postgres 16 container at session start.
  - The schema.sql is loaded into it once.
  - Each test gets a clean slate via TRUNCATE jobs (faster than dropping/recreating).
  - The FastAPI app is constructed in-process; httpx talks to it via ASGITransport
    (no real HTTP server, no port conflicts).
  - Backoff is overridden to tiny values so retry tests don't sleep for 30+ seconds.

Importing the app is deferred until AFTER env vars are set, otherwise
`get_settings()` (lru_cached) snapshots the wrong DSN.
"""
from __future__ import annotations

import os
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from testcontainers.postgres import PostgresContainer


SCHEMA_PATH = Path(__file__).resolve().parents[1] / "db" / "schema.sql"


# ────────────────────────────────────────────────────────────────────────────
# Event loop scope: SESSION.
# pytest-asyncio 0.24+ defaults to function-scoped loops, but we want one loop
# for the whole session so the asyncpg pool (session fixture) and tests
# (function fixtures) share the same loop. Without this, asyncpg raises
# 'got Future attached to a different loop' on every test.
#
# Configured in pyproject.toml as `asyncio_default_fixture_loop_scope = "session"`.
# ────────────────────────────────────────────────────────────────────────────


# ────────────────────────────────────────────────────────────────────────────
# Session-scoped: one Postgres container for the whole test run.
# ────────────────────────────────────────────────────────────────────────────


@pytest.fixture(scope="session")
def postgres_container() -> Iterator[PostgresContainer]:
    """Boots Postgres 16 once for the whole session. ~3-5s startup."""
    with PostgresContainer("postgres:16-alpine", driver=None) as pg:
        yield pg


@pytest.fixture(scope="session", autouse=True)
def _configure_env(postgres_container: PostgresContainer) -> Iterator[None]:
    """Inject test env vars BEFORE app modules are imported.

    autouse=True so every test session gets these. The DSN must be set before
    any `from job_queue.config import ...` runs, hence this is autouse and
    session-scoped.
    """
    dsn = postgres_container.get_connection_url().replace("postgresql+psycopg2://", "postgresql://")

    os.environ["DATABASE_URL"] = dsn
    # Tiny backoff so retry tests are fast and deterministic.
    os.environ["BACKOFF_BASE_SECONDS"] = "0.1"
    os.environ["BACKOFF_FACTOR"] = "2.0"
    os.environ["BACKOFF_CAP_SECONDS"] = "1.0"
    os.environ["BACKOFF_JITTER_RATIO"] = "0.0"  # deterministic delays
    os.environ["WORKER_LEASE_SECONDS"] = "10"
    os.environ["LOG_LEVEL"] = "WARNING"  # quiet noisy info logs in test output

    # Drop any cached settings from prior imports. lru_cache means the first
    # get_settings() call wins forever otherwise.
    from job_queue.config import get_settings
    get_settings.cache_clear()

    yield

    # Don't bother undoing — process exits.


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def _schema_loaded(_configure_env: None) -> AsyncIterator[None]:
    """Load schema.sql into the test container exactly once."""
    dsn = os.environ["DATABASE_URL"]
    sql = SCHEMA_PATH.read_text()
    conn = await asyncpg.connect(dsn=dsn)
    try:
        await conn.execute(sql)
    finally:
        await conn.close()
    yield


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def _app_pool(_schema_loaded: None) -> AsyncIterator[None]:
    """Initialise the app's asyncpg pool once per session."""
    from job_queue.db import close_pool, init_pool

    await init_pool()
    yield
    await close_pool()


# ────────────────────────────────────────────────────────────────────────────
# Per-test: clean slate.
# ────────────────────────────────────────────────────────────────────────────


@pytest_asyncio.fixture(loop_scope="session")
async def clean_db(_app_pool: None) -> AsyncIterator[None]:
    """TRUNCATE the jobs table before each test. Fast — no schema rebuild."""
    from job_queue.db import pool

    async with pool().acquire() as conn:
        await conn.execute("TRUNCATE TABLE jobs RESTART IDENTITY CASCADE")
    yield


@pytest_asyncio.fixture(loop_scope="session")
async def client(clean_db: None) -> AsyncIterator[AsyncClient]:
    """httpx AsyncClient bound to the FastAPI app via ASGITransport.

    No real HTTP server, no port. Each call goes straight through the ASGI stack
    so middleware, validation, and error handlers are all exercised — same as prod.
    """
    from job_queue.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest_asyncio.fixture(loop_scope="session")
async def db(_app_pool: None) -> AsyncIterator[asyncpg.Connection]:
    """Direct DB connection for assertions and white-box state changes."""
    from job_queue.db import pool

    async with pool().acquire() as conn:
        yield conn