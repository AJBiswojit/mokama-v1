"""Standard error envelope and the application error hierarchy.

Part B rule 11 fixes the wire shape::

    {"error": {"code": "...", "message": "...", "details": {...}, "request_id": "..."}}

Prompt 00 shipped the envelope and the handlers that guarantee it on *every*
failure, including unhandled bugs. Prompt 01 adds the ``AppError`` tree
(item 5), the machine-readable ``message_code`` that the client translates with
the catalogues in :mod:`app.core.i18n`, and the handlers that translate codes
instead of echoing English.

Two rules keep this honest:

* ``message`` is a stable, human-readable English fallback. It is never built
  from request input, so it cannot leak a secret or an attacker-controlled
  string into a log aggregator.
* ``details`` is explicitly for *non-sensitive* structured context. Pydantic
  validation details are reduced to location/type/message, never values.
"""

from __future__ import annotations

import http
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.i18n import parse_accept_language, t
from app.core.logging import get_logger
from app.core.request_context import current_request_id, request_id_for_error

logger = get_logger(__name__)

ERROR_ENVELOPE_KEY = "error"

# PROMPT_01 item 5 fixes these class names verbatim, so the N818 "Error" suffix
# convention is deliberately not applied to the AppError subclasses.
# ruff: noqa: N818

#: Fallback HTTP status -> code mapping for errors Starlette raises itself.
_CODE_FOR_STATUS: dict[int, str] = {
    400: "BAD_REQUEST",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    406: "NOT_ACCEPTABLE",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    415: "UNSUPPORTED_MEDIA_TYPE",
    422: "VALIDATION_FAILED",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    502: "BAD_GATEWAY",
    503: "SERVICE_UNAVAILABLE",
    504: "GATEWAY_TIMEOUT",
}


class AppError(Exception):
    """Base class for every *expected* application failure.

    Subclasses set ``code``, ``http_status`` and ``message_code`` as class
    attributes; instances carry the non-sensitive ``details`` that help a
    client react (which field failed, how long to wait) without describing
    internals.
    """

    code: str = "INTERNAL_ERROR"
    http_status: int = 500
    message_code: str = "error.internal"
    default_message: str = "An unexpected error occurred."

    def __init__(
        self,
        message: str | None = None,
        *,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.message = message or self.default_message
        self.details: dict[str, Any] = details or {}
        self.headers: dict[str, str] = headers or {}
        super().__init__(self.message)

    def to_envelope(self, *, request_id: str | None = None) -> dict[str, Any]:
        return error_envelope(
            code=self.code,
            message=self.message,
            details=self.details,
            message_code=self.message_code,
            request_id=request_id,
        )

    def __repr__(self) -> str:
        # Details are intentionally omitted: they can hold user-controlled keys.
        return f"{type(self).__name__}(code={self.code!r})"


class ValidationFailed(AppError):
    """Input failed validation (422).

    ``details["errors"]`` holds the reduced pydantic error list.
    """

    code = "VALIDATION_FAILED"
    http_status = 422
    message_code = "error.validation_failed"
    default_message = "Request validation failed."


class BadRequest(AppError):
    """Malformed but well-formed-JSON input, or an unparseable cursor (400)."""

    code = "BAD_REQUEST"
    http_status = 400
    message_code = "error.bad_request"
    default_message = "The request could not be processed."


class Unauthorized(AppError):
    """Missing, invalid or expired credentials (401)."""

    code = "UNAUTHENTICATED"
    http_status = 401
    message_code = "error.unauthorized"
    default_message = "Authentication is required."


class Forbidden(AppError):
    """Authenticated but not permitted (403)."""

    code = "FORBIDDEN"
    http_status = 403
    message_code = "error.forbidden"
    default_message = "You do not have permission to perform this action."


class NotFound(AppError):
    """The addressed resource does not exist or is not visible (404)."""

    code = "NOT_FOUND"
    http_status = 404
    message_code = "error.not_found"
    default_message = "The requested resource was not found."


class Conflict(AppError):
    """Generic state conflict (409)."""

    code = "CONFLICT"
    http_status = 409
    message_code = "error.conflict"
    default_message = "The request conflicts with the current state."


class InvalidStateTransition(AppError):
    """A state machine refused the transition (409).

    Part E state machines are authoritative; this error carries the current and
    requested states so the client can refresh without guessing.
    """

    code = "INVALID_STATE_TRANSITION"
    http_status = 409
    message_code = "error.invalid_state_transition"
    default_message = "That state change is not allowed."


class RateLimited(AppError):
    """Too many requests (429). ``Retry-After`` is always set."""

    code = "RATE_LIMITED"
    http_status = 429
    message_code = "error.rate_limited"
    default_message = "Too many requests. Please try again shortly."

    def __init__(
        self,
        message: str | None = None,
        *,
        retry_after: int | None = None,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        merged = dict(details or {})
        merged_headers = dict(headers or {})
        if retry_after is not None:
            merged.setdefault("retry_after_seconds", retry_after)
            merged_headers.setdefault("Retry-After", str(max(1, retry_after)))
        super().__init__(message, details=merged, headers=merged_headers)


class RateLimitUnavailable(AppError):
    """A security-critical limiter could not run (503).

    Deliberately *not* a silent allow: when Redis is down and the policy is
    fail-closed, the request is refused rather than admitted unthrottled.
    """

    code = "RATE_LIMIT_UNAVAILABLE"
    http_status = 503
    message_code = "error.rate_limit_unavailable"
    default_message = "Request protection is temporarily unavailable."

    def __init__(
        self,
        message: str | None = None,
        *,
        retry_after: int = 5,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        merged.setdefault("retry_after_seconds", retry_after)
        super().__init__(
            message,
            details=merged,
            headers={"Retry-After": str(max(1, retry_after))},
        )


class ServiceUnavailable(AppError):
    """A required dependency (for example the database) cannot serve fresh data (503).

    Used where a stale answer would be unsafe or wrong and the caller must retry.
    """

    code = "SERVICE_UNAVAILABLE"
    http_status = 503
    message_code = "error.service_unavailable"
    default_message = "The service is temporarily unavailable."


class ProviderError(AppError):
    """An external provider failed or returned an unusable answer (502).

    Provider *payloads* are never placed in ``details``: they can contain
    account identifiers or the raw request, which is exactly what a public
    error body must not carry.
    """

    code = "PROVIDER_ERROR"
    http_status = 502
    message_code = "error.provider_error"
    default_message = "A dependent service could not complete the request."


class IdempotencyConflict(AppError):
    """The same idempotency key was reused with a different request (409).

    Part M8: "Same key/different hash returns 409". The distinction between
    this and :class:`IdempotencyInProgress` matters operationally - this one is
    a client bug that will never succeed on retry.
    """

    code = "IDEMPOTENCY_KEY_REUSED"
    http_status = 409
    message_code = "error.idempotency_conflict"
    default_message = (
        "This Idempotency-Key was already used with a different request. "
        "Use a new key for a new operation."
    )


class IdempotencyInProgress(AppError):
    """An identical request holds the reservation right now (409).

    A retry is *correct* here, so ``Retry-After`` is supplied.
    """

    code = "IDEMPOTENCY_IN_PROGRESS"
    http_status = 409
    message_code = "error.idempotency_in_progress"
    default_message = "An identical request is still being processed."

    def __init__(
        self,
        message: str | None = None,
        *,
        retry_after: int = 1,
        details: dict[str, Any] | None = None,
    ) -> None:
        merged = dict(details or {})
        merged.setdefault("retry_after_seconds", retry_after)
        super().__init__(
            message,
            details=merged,
            headers={"Retry-After": str(max(1, retry_after))},
        )


class TransactionConflict(AppError):
    """A transaction could not be started, or was misused (500).

    Programmer error, surfaced as a controlled 500 rather than a stack trace:
    a nested Unit of Work or a commit attempted outside one must never reach
    the client as an unhandled exception.
    """

    code = "TRANSACTION_CONFLICT"
    http_status = 500
    message_code = "error.transaction_conflict"
    default_message = "The request could not be completed atomically."


class ExternalCallInTransaction(AppError):
    """A provider adapter was called while a database transaction was open (500).

    Part M8: external effects must not be attempted inside an open transaction,
    because a provider success followed by a rollback cannot be undone. This
    error makes the invariant enforceable at runtime rather than aspirational.
    """

    code = "EXTERNAL_CALL_IN_TRANSACTION"
    http_status = 500
    message_code = "error.external_call_in_transaction"
    default_message = "The request could not be completed safely."


def error_envelope(
    *,
    code: str,
    message: str,
    details: dict[str, Any] | None = None,
    message_code: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Build the envelope exactly as documented in Part B rule 11.

    ``message_code`` is additive: existing clients that read ``code`` are
    unaffected, and new clients translate ``message_code`` through
    :mod:`app.core.i18n`. Omitting it keeps the Prompt 00 shape intact for
    errors that have no catalogue entry.
    """
    body: dict[str, Any] = {
        "code": code,
        "message": message,
        "details": details or {},
    }
    if message_code:
        body["message_code"] = message_code
    body["request_id"] = request_id or current_request_id() or ""
    return {ERROR_ENVELOPE_KEY: body}


def _request_id(request: Request) -> str:
    """Correlate an error response with its log line, from any handler.

    Delegates to :func:`app.core.request_context.request_id_for_error` so the
    unhandled-exception path - which runs outside the request-id middleware - still
    produces an id instead of an empty string.
    """
    return request_id_for_error(request)


def _error_headers(request: Request, extra: dict[str, str] | None = None) -> dict[str, str]:
    """Headers for an error response: caller-supplied plus the correlation id.

    The request-id middleware sets ``X-Request-ID`` on the way *out*, but an
    exception unwinds past that assignment, and ``ServerErrorMiddleware`` (which
    renders an unhandled 500) sits outside every ``BaseHTTPMiddleware``. Stamping
    the header here is what guarantees that even a crash response carries the id
    that identifies its log line.
    """
    headers = dict(extra or {})
    if request.url.path.startswith("/api/v1/admin/"):
        headers.setdefault("Cache-Control", "no-store")
    header_name = getattr(request.app.state, "request_id_header", None)
    headers.setdefault(
        header_name if isinstance(header_name, str) else "X-Request-ID",
        _request_id(request),
    )
    return headers


def _negotiated_message(request: Request, message_code: str, default: str) -> str:
    language = parse_accept_language(request.headers.get("accept-language"))
    translated = t(message_code, language)
    return translated if translated != message_code else default


def register_exception_handlers(app: FastAPI) -> None:
    """Install the handlers that guarantee the envelope on every error."""

    @app.exception_handler(AppError)
    async def _app_error(request: Request, exc: AppError) -> JSONResponse:
        # 5xx is a server-side problem: log it with a stack, hide the payload.
        if exc.http_status >= 500:
            logger.error(
                "app_error",
                code=exc.code,
                path=request.url.path,
                method=request.method,
                error_type=type(exc).__name__,
            )
        else:
            logger.info(
                "app_error",
                code=exc.code,
                path=request.url.path,
                method=request.method,
                status=exc.http_status,
            )
        content = exc.to_envelope(request_id=_request_id(request))
        if exc.message == exc.default_message:
            content[ERROR_ENVELOPE_KEY]["message"] = _negotiated_message(
                request, exc.message_code, exc.default_message
            )
        return JSONResponse(
            status_code=exc.http_status,
            content=content,
            headers=_error_headers(request, exc.headers),
        )

    @app.exception_handler(StarletteHTTPException)
    async def _http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = _CODE_FOR_STATUS.get(exc.status_code, "HTTP_ERROR")
        phrase = http.HTTPStatus(exc.status_code).phrase if _known_status(exc.status_code) else code
        return JSONResponse(
            status_code=exc.status_code,
            content=error_envelope(code=code, message=phrase, request_id=_request_id(request)),
            headers=_error_headers(request, getattr(exc, "headers", None) or {}),
        )

    @app.exception_handler(RequestValidationError)
    async def _validation_exception(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=ValidationFailed.http_status,
            content=error_envelope(
                code=ValidationFailed.code,
                message=_negotiated_message(
                    request,
                    ValidationFailed.message_code,
                    ValidationFailed.default_message,
                ),
                details={"errors": _jsonable_errors(exc)},
                message_code=ValidationFailed.message_code,
                request_id=_request_id(request),
            ),
            headers=_error_headers(request),
        )

    @app.exception_handler(Exception)
    async def _unhandled_exception(request: Request, exc: Exception) -> JSONResponse:
        # Database exceptions may contain failing row details, even with bound parameters hidden.
        log = logger.error if request.url.path.startswith("/api/v1/admin/") else logger.exception
        log(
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
                message_code="error.internal",
                request_id=_request_id(request),
            ),
            headers=_error_headers(request),
        )


def _known_status(status_code: int) -> bool:
    try:
        http.HTTPStatus(status_code)
    except ValueError:
        return False
    return True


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
