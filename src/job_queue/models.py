"""Domain types. Pydantic models for the API boundary."""
from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


# Brief calls this "type". We use Python variable name `job_type` internally to avoid
# shadowing the `type` builtin, but the API field, DB column, and JSON keys all say "type".
JobType = Literal["email", "webhook", "report", "batch"]


class JobStatus(str, Enum):
    # Order matches schema enum. Brief lists 'scheduled' as a real status — modeled as
    # a separate state from 'pending' so the API contract reports "scheduled" for jobs
    # whose available_at is still in the future.
    scheduled = "scheduled"
    pending = "pending"
    processing = "processing"
    completed = "completed"
    failed = "failed"
    cancelled = "cancelled"


class CreateJobRequest(BaseModel):
    """POST /jobs body. Brief uses `type`; we expose it as `type` here too.

    `available_at` is optional — when present and in the future, the created job
    starts in 'scheduled' status; otherwise 'pending'.
    """
    model_config = ConfigDict(extra="forbid")

    type: JobType
    payload: dict[str, Any] = Field(default_factory=dict)
    priority: int = Field(0, ge=-100, le=100)
    max_attempts: int = Field(3, ge=1, le=20)
    idempotency_key: str | None = Field(None, min_length=1, max_length=200)
    available_at: datetime | None = None


class JobResponse(BaseModel):
    """GET /jobs/:id response.

    NOTE: extra="forbid" was intentionally removed from the response model.
    `forbid` is correct on inputs (catches client typos) but on outputs it would
    break us the moment we add a new column — every existing call site that
    constructs JobResponse without the new field would 500.
    """
    model_config = ConfigDict(extra="ignore")

    id: UUID
    type: str
    status: JobStatus
    priority: int
    attempts: int
    max_attempts: int
    available_at: datetime
    payload: dict[str, Any] = Field(default_factory=dict)
    progress: int | None = None
    retry_delay_seconds: float | None = None
    last_error: str | None = None
    result: dict[str, Any] | None = None
    # Operational fields. Useful for /health and crash-recovery demo.
    picked_by: str | None = None
    lease_expires_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    # Brief asks for this explicitly. Set when status transitions to 'completed'.
    completed_at: datetime | None = None