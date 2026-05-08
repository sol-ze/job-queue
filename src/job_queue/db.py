"""asyncpg connection pool. One pool per process, created at startup, closed at shutdown."""
from __future__ import annotations
import asyncpg
from contextlib import asynccontextmanager
from typing import AsyncIterator

from job_queue.config import get_settings

_pool: asyncpg.Pool | None = None


async def init_pool() -> asyncpg.Pool:
    """Called once on app startup. Idempotent."""
    global _pool
    if _pool is not None:
        return _pool
    s = get_settings()
    _pool = await asyncpg.create_pool(
        dsn=s.database_url,
        min_size=s.db_pool_min_size,
        max_size=s.db_pool_max_size,
        command_timeout=30,  # safety: no query hangs forever
    )
    return _pool


async def close_pool() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def pool() -> asyncpg.Pool:
    """Accessor used by the repo layer. Fails loudly if init was skipped."""
    if _pool is None:
        raise RuntimeError("DB pool not initialized. Call init_pool() at startup.")
    return _pool


@asynccontextmanager
async def connection() -> AsyncIterator[asyncpg.Connection]:
    """Acquire a connection from the pool. Use in `async with` blocks."""
    async with pool().acquire() as conn:
        yield conn