"""Standard error envelope (Part B rule 11).

Prompt 01 builds the full :class:`AppError` hierarchy, per-code subclasses and
translated messages. Prompt 00 ships only the envelope and the handlers needed
to prove that *every* error - including an unhandled bug - leaves the process
in the documented shape::

    {"error": {"code": "...", "message": "...", "details": {...}, "request_id": "..."}}
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.logging import get_logger
from app.core.request_context import current_request_id

logger = get_logger(__name__)

ERROR_ENVELOPE_KEY = "error"

_CODE_FOR_STATUS: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "VALIDATION_FAILED",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
}


def error_envelope(
    *,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Build the envelope exactly as documented in Part B rule 11."""
    return {
        ERROR_ENVELOPE_KEY: {
            "code": code,
            "message": message,
            "details": details or {},
            "request_id": request_id or current_request_id() or "",
        }
    }


def _request_id(request: Request) -> str:
    header = request.headers.get("X-Request-ID")
    return current_request_id() or (header or "")


def register_exception_handlers(app: FastAPI) -> None:
    """Install the handlers that guarantee the envelope on every error."""

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _CODE_FOR_STATUS.get(exc.status_code, "HTTP_ERROR")
        detail = exc.detail if isinstance(exc.detail, str) else code
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(code=code, message=detail, request_id=current_request_id()),
            headers=getattr(exc, "headers", None) or {},
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_exception(_: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content=error_envelope(
                code="VALIDATION_FAILED",
                message="Request validation failed.",
                details={"errors": _jsonable_errors(exc)},
                request_id=current_request_id(),
            ),
        )

    @app.exception_handler(Exception)
    async def _unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        logger.exception(
            "unhandled_exception",
            path=request.url.path,
            method=request.method,
            error_type=type(exc).__name__,
        )
        return JSONResponse(
            status_code=500,
            content=error_envelope(
                code="INTERNAL_ERROR",
                message="An unexpected error occurred.",
                request_id=_request_id(request),
            ),
        )


def _jsonable_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    """Serialise pydantic errors without leaking input payloads."""
    cleaned: list[dict[str, Any]] = []
    for error in exc.errors():
        cleaned.append(
            {
                "loc": [str(part) for part in error.get("loc", ())],
                "type": str(error.get("type", "unknown")),
                "msg": str(error.get("msg", "")),
            }
        )
    return cleaned
