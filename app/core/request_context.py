"""Request correlation middleware.

Part C4: accept ``X-Request-ID`` or generate one, return it on every response
and include it in every log line. The error envelope (Part B rule 11) also
carries it, so the value lives in a context variable that the exception
handlers in Prompt 01 can read.
"""

from __future__ import annotations

import uuid
from contextvars import ContextVar

import structlog
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

_REQUEST_ID_CTX: ContextVar[str | None] = ContextVar("request_id", default=None)

#: Reject absurdly long client ids: they would poison log lines.
MAX_REQUEST_ID_LENGTH = 128


def current_request_id() -> str | None:
    return _REQUEST_ID_CTX.get()


def _sanitise_request_id(raw: str | None) -> str:
    if raw:
        candidate = raw.strip()
        if 0 < len(candidate) <= MAX_REQUEST_ID_LENGTH and candidate.isprintable():
            return candidate
    return uuid.uuid4().hex


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Attach a request id to the context, the log and the response."""

    def __init__(self, app: object, *, header_name: str = "X-Request-ID") -> None:
        super().__init__(app)  # type: ignore[arg-type]
        self.header_name = header_name

    async def dispatch(self, request: Request, call_next: RequestResponseEndpoint) -> Response:
        request_id = _sanitise_request_id(request.headers.get(self.header_name))
        token = _REQUEST_ID_CTX.set(request_id)
        structlog.contextvars.bind_contextvars(request_id=request_id)
        try:
            response = await call_next(request)
        finally:
            structlog.contextvars.unbind_contextvars("request_id")
            _REQUEST_ID_CTX.reset(token)
        response.headers[self.header_name] = request_id
        return response
