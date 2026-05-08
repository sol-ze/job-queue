"""Runtime config. Read once at startup from env vars; never re-read."""
import os
from functools import lru_cache
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = Field(..., description="Postgres DSN, e.g. postgresql://user:pw@host:5432/db")
    log_level: str = Field("INFO")

    # Worker tuning. Defaults are sane; override via env in prod.
    worker_concurrency: int = Field(4, ge=1, le=64)
    worker_poll_interval_seconds: float = Field(1.0, ge=0.1, le=10.0)
    worker_lease_seconds: int = Field(60, ge=10, le=3600)

    # Lease sweeper: reclaims jobs whose worker crashed mid-flight (lease expired).
    # 30s = half the default lease, so a stuck job is picked up within ~1 lease cycle.
    lease_sweep_interval_seconds: float = Field(30.0, ge=5.0, le=300.0)

    # Pool tuning. Postgres default max_connections=100; stay well under.
    db_pool_min_size: int = Field(2, ge=1)
    db_pool_max_size: int = Field(10, ge=1)

    # Retry backoff. Defaults match brief: 30s, 60s, 120s for attempts 2, 3, 4.
    # Override for fast demos: BACKOFF_BASE_SECONDS=3 BACKOFF_FACTOR=2.24
    backoff_base_seconds: float = Field(30.0, ge=0.1, le=600.0)
    backoff_factor: float = Field(2.0, ge=1.0, le=10.0)
    backoff_cap_seconds: float = Field(600.0, ge=1.0, le=3600.0)
    backoff_jitter_ratio: float = Field(0.10, ge=0.0, le=1.0)

    job_handler_timeout_seconds: float = 300.0  # 5 min default; lease must be >= this

    # Added to test multi-worker
    worker_id: str = Field(
    default_factory=lambda: os.environ.get("HOSTNAME", "worker-local"),
    description="Identifier for this worker process. Defaults to container hostname.",
    )


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached so config is read once. lru_cache here is the Pythonic singleton."""
    return Settings()  # type: ignore[call-arg]