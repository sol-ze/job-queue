"""Per-request correlation ID. Honors inbound X-Request-ID, else mints one."""
import uuid

import structlog
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request


class RequestIDMiddleware(BaseHTTPMiddleware):
    """Bind a request_id to structlog contextvars for the duration of the request.

    Equivalent to ASP.NET Core's RequestId middleware or Express's express-request-id.
    """

    async def dispatch(self, request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid.uuid4())

        # contextvars-scoped: every log inside this request sees request_id
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(
            request_id=request_id,
            method=request.method,
            path=request.url.path,
        )

        log = structlog.get_logger()
        log.info("request.start")

        try:
            response = await call_next(request)
        except Exception:
            log.exception("request.failed")
            raise

        log.info("request.complete", status_code=response.status_code)
        response.headers["X-Request-ID"] = request_id
        return response