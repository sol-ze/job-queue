"""Mock batch handler. Per brief: process multiple items with small delay, track progress %, return summary.

Implementation: process items sequentially in-process, updating progress after each one.
The lease auto-extends only via mark_succeeded; for long batches we count on a generous lease.
"""
from __future__ import annotations
import asyncio
import random
from typing import Any
from uuid import UUID

from pydantic import BaseModel, Field

from job_queue.worker_repo import update_progress


class BatchItem(BaseModel):
    id: str = Field(min_length=1, max_length=100)
    data: dict[str, Any] = Field(default_factory=dict)


class BatchPayload(BaseModel):
    items: list[BatchItem] = Field(min_length=1, max_length=1000)


class BatchHandler:
    payload_schema = BatchPayload

    async def execute_with_context(self, *, job_id: UUID, payload: dict[str, Any]) -> dict[str, Any]:
        p = BatchPayload.model_validate(payload)
        total = len(p.items)
        succeeded = 0
        failed: list[str] = []

        # Initialize progress so the API immediately shows 0% for batch jobs.
        await update_progress(job_id, 0)

        for idx, item in enumerate(p.items, start=1):
            # Small delay per item; ~10% chance of per-item failure (mock).
            await asyncio.sleep(random.uniform(0.1, 0.3))
            if random.random() < 0.10:
                failed.append(item.id)
            else:
                succeeded += 1

            # Update progress 0-100 after each item. Round down so 100% only at the end.
            pct = int((idx / total) * 100)
            await update_progress(job_id, pct)

        return {
            "total": total,
            "succeeded": succeeded,
            "failed": len(failed),
            "failed_ids": failed,
        }