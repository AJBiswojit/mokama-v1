"""Request correlation middleware.

Part C4: accept ``X-Request-ID`` or generate one, return it on every response
and include it in every log line. The error envelope (Part B rule 11) also
carries it, so the value lives in a context variable that the exception
handlers in Prompt 01 can read.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from contextvars import ContextVar
from typing import Any

import structlog
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

_REQUEST_ID_CTX: ContextVar[str | None] = ContextVar("request_id", default=None)

#: Header the request id travels on, in and out.
DEFAULT_REQUEST_ID_HEADER = "X-Request-ID"

#: Reject absurdly long client ids: they would poison log lines.
MAX_REQUEST_ID_LENGTH = 128


def current_request_id() -> str | None:
    return _REQUEST_ID_CTX.get()


def _raw_header_request_id(scope: Mapping[str, Any], header_name: str) -> str | None:
    """Read the request id straight from the ASGI scope.

    Needed because Starlette's generic 500 handler runs in
    ``ServerErrorMiddleware``, which is **outside** every ``BaseHTTPMiddleware``
    - so by the time an unhandled exception is rendered, both the context
    variable and the response headers set by :class:`RequestContextMiddleware`
    have been discarded. Reading the raw header is the only way a 500 response can
    still carry a correlation id, and without one support cannot find the single
    log line that explains the failure.
    """
    raw_headers = scope.get("headers") or []
    wanted = header_name.lower().encode()
    for name, value in raw_headers:
        if name.lower() == wanted:
            try:
                return bytes(value).decode("latin-1")
            except (UnicodeDecodeError, TypeError):  # pragma: no cover - defensive
                return None
    return None


#: Attribute used to pin one request id onto the ASGI scope.
_SCOPE_REQUEST_ID_KEY = "mokama.request_id"


def request_id_for_error(request: Request) -> str:
    """The id to stamp on an error response, from any layer of the stack.

    Preference order: the context variable (set for the whole request by the
    middleware), then a value already pinned on the scope, then the client's
    header, then a fresh id.

    The scope pin matters: an unhandled exception is rendered by
    ``ServerErrorMiddleware``, which computes the body *and* the headers in one
    pass, but a handler called again for the same request must produce the same
    id. Without the pin, two calls generate two random ids and the response body
    stops matching its own ``X-Request-ID`` header - which silently breaks the
    only correlation support has for a 500.
    """
    existing = current_request_id()
    if existing:
        request.scope[_SCOPE_REQUEST_ID_KEY] = existing
        return existing

    pinned = request.scope.get(_SCOPE_REQUEST_ID_KEY)
    if isinstance(pinned, str) and pinned:
        return pinned

    header_name = getattr(request.app.state, "request_id_header", DEFAULT_REQUEST_ID_HEADER)
    raw = _raw_header_request_id(request.scope, header_name)
    resolved = _sanitise_request_id(raw) if raw else uuid.uuid4().hex
    request.scope[_SCOPE_REQUEST_ID_KEY] = resolved
    return resolved


#: Characters a client-supplied request id may contain.
#:
#: Deliberately narrow. The id is echoed in a response header *and* written into
#: every log line for the request, so anything printable used to pass: a client
#: could set ``X-Request-ID: <script>alert(1)</script>`` and that exact string
#: appeared in the header, the JSON logs and the error body (verified during the
#: pre-merge audit). Log-injection and downstream-XSS are the consequences, and a
#: correlation id has no legitimate need for markup. A rejected id is replaced by
#: a generated one rather than rejected with an error: a bad trace header must not
#: fail a request.
_ALLOWED_REQUEST_ID = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:/+=@"
)


def is_valid_request_id(candidate: str) -> bool:
    """Whether ``candidate`` is a safe, well-formed request id."""
    return (
        0 < len(candidate) <= MAX_REQUEST_ID_LENGTH
        and candidate.isprintable()
        and all(char in _ALLOWED_REQUEST_ID for char in candidate)
    )


def _sanitise_request_id(raw: str | None) -> str:
    if raw:
        candidate = raw.strip()
        if is_valid_request_id(candidate):
            return candidate
    return uuid.uuid4().hex


class RequestContextMiddleware(BaseHTTPMiddleware):
    """Attach a request id to the context, the log and the response."""

    def __init__(self, app: object, *, header_name: str = DEFAULT_REQUEST_ID_HEADER) -> None:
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
