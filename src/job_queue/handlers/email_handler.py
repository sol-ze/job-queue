"""Mock email handler. Per brief: sleep 1-3s, always succeeds, return mock message ID."""
from __future__ import annotations

import asyncio
import random
import uuid
from typing import Any

from pydantic import BaseModel, EmailStr, Field


class EmailPayload(BaseModel):
    to: EmailStr
    subject: str = Field(default="(no subject)", max_length=200)
    body: str = Field(default="", max_length=10_000)


class EmailHandler:
    payload_schema = EmailPayload

    async def execute(self, payload: dict[str, Any]) -> dict[str, Any]:
        p = EmailPayload.model_validate(payload)
        # Brief: sleep 1-3 seconds.
        await asyncio.sleep(random.uniform(1.0, 3.0))
        # Brief: always succeeds, returns mock message ID.
        return {
            "sent_to": p.to,
            "message_id": f"msg_{uuid.uuid4().hex[:16]}",
            "subject": p.subject,
        }