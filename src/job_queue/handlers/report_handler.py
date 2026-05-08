"""Mock report handler. Per brief: sleep 3-5s, always succeeds, return mock file URL."""
from __future__ import annotations
import asyncio
import random
from typing import Any, Literal

from pydantic import BaseModel, Field


class ReportPayload(BaseModel):
    report_type: Literal["daily", "weekly", "monthly", "custom"]
    parameters: dict[str, Any] = Field(default_factory=dict)


class ReportHandler:
    payload_schema = ReportPayload

    async def execute(self, payload: dict[str, Any]) -> dict[str, Any]:
        p = ReportPayload.model_validate(payload)
        # Sleep 3-5 seconds, always succeeds, return mock file URL
        await asyncio.sleep(random.uniform(3.0, 5.0))
        return {
            "report_type": p.report_type,
            "output_url": f"s3://reports/{p.report_type}/{random.randint(100000, 999999)}.pdf",
        }