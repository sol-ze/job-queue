"""Plugin registry for job handlers. Adding a new handler = one new file + one register call."""
from __future__ import annotations

from job_queue.handlers.base import JobHandler, PermanentError, TransientError
from job_queue.handlers.email_handler import EmailHandler
from job_queue.handlers.webhook_handler import WebhookHandler
from job_queue.handlers.report_handler import ReportHandler
from job_queue.handlers.batch_handler import BatchHandler


_registry: dict[str, JobHandler] = {}


def register_handler(job_type: str, handler: JobHandler) -> None:
    """Param `job_type` (not `type`) to avoid shadowing builtin. Brief calls it 'type'."""
    if job_type in _registry:
        raise ValueError(f"Handler already registered for type '{job_type}'")
    _registry[job_type] = handler


def get_handler(job_type: str) -> JobHandler | None:
    return _registry.get(job_type)


def registered_types() -> list[str]:
    return sorted(_registry.keys())


# Register all built-in handlers at import time.
register_handler("email", EmailHandler())
register_handler("webhook", WebhookHandler())
register_handler("report", ReportHandler())
register_handler("batch", BatchHandler())


__all__ = [
    "JobHandler", "TransientError", "PermanentError",
    "register_handler", "get_handler", "registered_types",
]