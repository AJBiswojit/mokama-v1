"""End-to-end error handling through a real ASGI application.

PROMPT_01 "Done when": *a deliberate error returns the standard envelope*. This
module proves that for every route an error can take out of a request: an
``AppError``, a Starlette ``HTTPException``, a pydantic validation failure, an
unhandled bug, and a request id supplied by the caller.

It also asserts the two properties a client depends on and a regression would
quietly break: the envelope never widens, and a 5xx never leaks internals.
"""

from __future__ import annotations

from typing import Any

import pytest
from app.core.config import AppEnv, Settings
from app.core.errors import (
    AppError,
    Conflict,
    Forbidden,
    NotFound,
    RateLimited,
    ValidationFailed,
    register_exception_handlers,
)
from app.core.request_context import MAX_REQUEST_ID_LENGTH, RequestContextMiddleware
from fastapi import FastAPI, HTTPException, Query
from httpx import ASGITransport, AsyncClient

from tests.support import assert_error_envelope

pytestmark = pytest.mark.integration


@pytest.fixture
def app() -> FastAPI:
    app = FastAPI()
    register_exception_handlers(app)
    app.add_middleware(RequestContextMiddleware)

    @app.get("/raises/app-error")
    async def raises_app_error() -> None:
        raise NotFound("no such job")

    @app.get("/raises/forbidden")
    async def raises_forbidden() -> None:
        raise Forbidden()

    @app.get("/raises/conflict")
    async def raises_conflict() -> None:
        raise Conflict("job already taken", details={"reason": "taken"})

    @app.get("/raises/rate-limited")
    async def raises_rate_limited() -> None:
        raise RateLimited(retry_after=42)

    @app.get("/raises/http-exception")
    async def raises_http() -> None:
        raise HTTPException(status_code=404, detail="gone")

    @app.get("/raises/http-418")
    async def raises_teapot() -> None:
        raise HTTPException(status_code=418)

    @app.get("/raises/custom-599")
    async def raises_custom() -> None:
        raise HTTPException(status_code=599)

    @app.get("/raises/validation")
    async def raises_validation(limit: int = Query(..., ge=1, le=10)) -> dict[str, int]:
        return {"limit": limit}

    @app.get("/raises/bug")
    async def raises_bug() -> None:
        raise RuntimeError("internal detail that must not reach the client: /srv/secret")

    @app.get("/ok")
    async def ok() -> dict[str, str]:
        return {"status": "ok"}

    return app


@pytest.fixture
async def client(app: FastAPI) -> Any:
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://testserver",
    ) as client:
        yield client


async def test_app_error_returns_its_own_status_and_code(client: Any) -> None:
    response = await client.get("/raises/app-error")
    error = assert_error_envelope(response, status=404, code="NOT_FOUND")
    assert error["message"] == "no such job"
    assert error["message_code"] == "error.not_found"


async def test_forbidden_is_403_without_leaking_the_reason(client: Any) -> None:
    response = await client.get("/raises/forbidden")
    assert_error_envelope(response, status=403, code="FORBIDDEN")


async def test_conflict_preserves_details(client: Any) -> None:
    response = await client.get("/raises/conflict")
    error = assert_error_envelope(response, status=409, code="CONFLICT")
    assert error["details"] == {"reason": "taken"}


async def test_rate_limited_sets_retry_after(client: Any) -> None:
    response = await client.get("/raises/rate-limited")
    assert response.status_code == 429
    assert response.headers["Retry-After"] == "42"
    assert_error_envelope(response, code="RATE_LIMITED")


async def test_http_exception_is_converted(client: Any) -> None:
    response = await client.get("/raises/http-exception")
    assert_error_envelope(response, status=404, code="NOT_FOUND")


async def test_unmapped_http_status_falls_back_to_its_phrase(client: Any) -> None:
    response = await client.get("/raises/http-418")
    assert response.status_code == 418
    assert response.json()["error"]["code"] == "HTTP_ERROR"


async def test_unknown_http_status_does_not_raise(client: Any) -> None:
    """``http.HTTPStatus(599)`` raises; the handler must not."""
    response = await client.get("/raises/custom-599")
    assert response.status_code == 599
    assert response.json()["error"]["code"] == "HTTP_ERROR"


async def test_validation_error_lists_fields_but_not_values(client: Any) -> None:
    response = await client.get("/raises/validation?limit=999")
    error = assert_error_envelope(response, status=422, code="VALIDATION_FAILED")
    assert error["message_code"] == ValidationFailed.message_code
    details = error["details"]
    assert isinstance(details, dict)
    errors = details["errors"]
    assert errors and "loc" in errors[0]
    # The submitted value must not be echoed back into an error body. Check the
    # echoed error fields themselves, not the serialised envelope: the envelope
    # carries a random uuid4 request id, which contains the substring "999" about
    # 1.5% of the time and made this assertion flake in CI.
    assert "999" not in str(details)


async def test_unhandled_exception_is_a_clean_500(client: Any) -> None:
    response = await client.get("/raises/bug")
    error = assert_error_envelope(response, status=500, code="INTERNAL_ERROR")
    assert error["message"] == "An unexpected error occurred."
    # No stack, no path, no internal wording.
    assert "/srv/secret" not in response.text
    assert "internal detail" not in response.text
    assert "RuntimeError" not in response.text


async def test_every_response_carries_a_request_id(client: Any) -> None:
    for path in ("/ok", "/raises/app-error", "/raises/bug", "/raises/validation?limit=0"):
        response = await client.get(path)
        assert response.headers.get("X-Request-ID"), f"{path} has no correlation header"
        if response.status_code >= 400:
            assert response.json()["error"]["request_id"] == response.headers["X-Request-ID"]


async def test_client_supplied_request_id_is_echoed(client: Any) -> None:
    response = await client.get("/raises/app-error", headers={"X-Request-ID": "client-trace-123"})
    assert response.headers["X-Request-ID"] == "client-trace-123"
    assert response.json()["error"]["request_id"] == "client-trace-123"


async def test_hostile_request_id_is_replaced_not_reflected(client: Any) -> None:
    """A request id is attacker-controlled: it must not reach logs raw."""
    response = await client.get("/raises/app-error", headers={"X-Request-ID": "x" * 500})
    echoed = response.headers["X-Request-ID"]
    assert echoed != "x" * 500
    assert len(echoed) <= 128


async def test_envelope_shape_never_widens(client: Any) -> None:
    """A client parsing ``error`` must never meet a surprise top-level key."""
    for path in (
        "/raises/app-error",
        "/raises/http-exception",
        "/raises/validation?limit=0",
        "/raises/bug",
        "/raises/rate-limited",
    ):
        response = await client.get(path)
        assert set(response.json()) == {"error"}, path


async def test_app_error_subclasses_are_all_handled(app: FastAPI) -> None:
    """A new ``AppError`` subclass must not fall through to the generic 500."""
    subclassed = FastAPI()
    register_exception_handlers(subclassed)

    class CustomFailureError(AppError):
        code = "CUSTOM_FAILURE"
        http_status = 418
        message_code = "error.internal"

    @subclassed.get("/custom")
    async def custom() -> None:
        raise CustomFailureError("teapot")

    async with AsyncClient(
        transport=ASGITransport(app=subclassed, raise_app_exceptions=False),
        base_url="http://t",
    ) as http:
        response = await http.get("/custom")
    assert response.status_code == 418
    assert response.json()["error"]["code"] == "CUSTOM_FAILURE"


async def test_health_endpoints_keep_their_contract() -> None:
    """Prompt 00 behaviour must survive: /healthz never touches dependencies."""
    from app.main import create_app

    from tests.support import lifespan_client

    application = create_app(
        Settings(
            _env_file=None,
            app_env=AppEnv.TEST,
            database_url="postgresql+asyncpg://postgres@127.0.0.1:6399/nonexistent_test",
            redis_url="redis://127.0.0.1:6399/1",
            db_readiness_timeout_seconds=0.2,
            redis_socket_timeout_seconds=0.2,
            redis_connect_timeout_seconds=0.2,
        )
    )
    # The readiness path needs the lifespan, which is what creates the engine and
    # Redis client. ``/healthz`` must answer regardless.
    async with lifespan_client(application) as http:
        live = await http.get("/healthz")
        assert live.status_code == 200, "liveness must not depend on the database"
        ready = await http.get("/readyz")
        assert ready.status_code == 503, "readiness must report the broken dependencies"
        body = ready.json()
        assert body["status"] != "ok"


# --- client-supplied request id (audit finding) ---------------------------
# `_sanitise_request_id` used to accept *any* printable string. A client could
# therefore choose the id echoed in the response header and written into every
# log line for the request; `<script>alert(1)</script>` passed validation and
# appeared verbatim in the header, the JSON logs and the 400 body.


@pytest.mark.parametrize(
    "hostile",
    [
        "<script>alert(1)</script>",
        "id with spaces",
        "id%00null",
        '"quoted"',
        "id;drop",
        # Non-ASCII never reaches the server: the HTTP client refuses to encode
        # it, which is why the validator only has to handle ASCII payloads.
        "id{brace}",
    ],
)
async def test_client_request_id_with_unsafe_characters_is_replaced(
    client: Any, hostile: str
) -> None:
    response = await client.get("/raises/app-error", headers={"X-Request-ID": hostile})
    echoed = response.headers["x-request-id"]
    assert echoed != hostile, f"hostile id was echoed: {hostile!r}"
    assert echoed.isalnum(), f"replacement is not a generated hex id: {echoed!r}"
    assert response.json()["error"]["request_id"] == echoed


async def test_legitimate_client_request_id_is_preserved(client: Any) -> None:
    """Sanitising must not throw away a real trace id (that defeats the purpose)."""
    response = await client.get("/raises/app-error", headers={"X-Request-ID": "trace-7f3a:1.2"})
    assert response.headers["x-request-id"] == "trace-7f3a:1.2"
    assert response.json()["error"]["request_id"] == "trace-7f3a:1.2"


async def test_oversized_client_request_id_is_replaced(client: Any) -> None:
    too_long = "a" * (MAX_REQUEST_ID_LENGTH + 1)
    response = await client.get("/raises/app-error", headers={"X-Request-ID": too_long})
    assert response.headers["x-request-id"] != too_long
    assert len(response.headers["x-request-id"]) <= MAX_REQUEST_ID_LENGTH


async def test_body_and_header_request_id_agree_on_an_unhandled_error(client: Any) -> None:
    """The 500 path renders body and headers in separate layers; they must agree."""
    response = await client.get("/raises/bug")
    assert response.status_code == 500
    header_id = response.headers["x-request-id"]
    assert response.json()["error"]["request_id"] == header_id
