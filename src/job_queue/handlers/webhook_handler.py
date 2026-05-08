"""Mock webhook handler. Per brief: sleep 1-2s, 80% success / 20% failure."""
from __future__ import annotations
import asyncio
import random
from typing import Any

from pydantic import BaseModel, Field, HttpUrl

from job_queue.handlers.base import TransientError


class WebhookPayload(BaseModel):
    url: HttpUrl
    body: dict[str, Any] = Field(default_factory=dict)


class WebhookHandler:
    payload_schema = WebhookPayload

    async def execute(self, payload: dict[str, Any]) -> dict[str, Any]:
        p = WebhookPayload.model_validate(payload)
        """  Sleep 1-2 seconds. 80% success rate, 20% simulated failure """
        await asyncio.sleep(random.uniform(1.0, 2.0))
        if random.random() < 0.20:
            raise TransientError("Simulated webhook failure")
        return {
            "url": str(p.url),
            "status_code": 200,
        }