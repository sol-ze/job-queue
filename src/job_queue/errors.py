"""Central error model. All API errors share this shape so clients parse one schema."""
from __future__ import annotations
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel
import structlog

log = structlog.get_logger()


class ApiError(Exception):
    """Application-level error. The handler maps it to a JSON response."""
    def __init__(self, *, status_code: int, code: str, message: str, details: dict | None = None):
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}
        super().__init__(message)


class ErrorBody(BaseModel):
    code: str
    message: str
    details: dict = {}


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(ApiError)
    async def _api_error(_: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=ErrorBody(code=exc.code, message=exc.message, details=exc.details).model_dump(),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation(_: Request, exc: RequestValidationError) -> JSONResponse:
        # FastAPI's default 422 body is verbose. Flatten to our shape.
        return JSONResponse(
            status_code=422,
            content=ErrorBody(
                code="validation_error",
                message="Request body failed validation.",
                details={"errors": exc.errors()},
            ).model_dump(),
        )

    @app.exception_handler(Exception)
    async def _unhandled(_: Request, exc: Exception) -> JSONResponse:
        # Never leak internals. Log the real reason; return a sanitized message.
        log.error("unhandled_exception", exc_type=type(exc).__name__, error=str(exc))
        return JSONResponse(
            status_code=500,
            content=ErrorBody(code="internal_error", message="Internal server error.").model_dump(),
        )