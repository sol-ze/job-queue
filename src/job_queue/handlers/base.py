"""Handler protocol + the two error types that drive retry logic."""
from __future__ import annotations
from typing import Any, Protocol, Type
from pydantic import BaseModel


class TransientError(Exception):
    """Retry me. Network glitch, rate limit, temporary unavailability."""


class PermanentError(Exception):
    """Don't retry. Bad input, missing resource, business rule violation."""


class JobHandler(Protocol):
    payload_schema: Type[BaseModel]

    async def execute(self, payload: dict[str, Any]) -> dict[str, Any]: ...