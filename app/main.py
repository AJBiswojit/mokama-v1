"""ASGI application factory for the MoKama API.

Prompt 00 scope: process skeleton, configuration safeguards, lifecycle-managed
engine/Redis, request correlation, the error envelope, and the two health
signals. No business logic and no ``/api/v1`` routers exist yet - those arrive
with Prompts 01+.

Run locally::

    uvicorn app.main:create_app --factory --reload
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Final

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.health import API_VERSION
from app.api.health import router as health_router
from app.core.config import Settings, get_settings
from app.core.db import create_engine
from app.core.errors import register_exception_handlers
from app.core.logging import configure_logging, get_logger
from app.core.redis import create_redis
from app.core.request_context import RequestContextMiddleware

APP_NAME: Final[str] = "MoKama API"


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the FastAPI application.

    ``settings`` may be injected by tests. When omitted the environment is read
    through the cached accessor, which raises
    :class:`app.core.config.ConfigurationError` for unsafe production settings -
    the process then fails to start, as Part C5 requires.
    """
    settings = settings or get_settings()
    configure_logging(settings)
    logger = get_logger(__name__)

    app = FastAPI(
        title=settings.app_name,
        version=API_VERSION,
        description="MoKama backend. Bootstrap build (Prompt 00): health signals only.",
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
        swagger_ui_parameters={"persistAuthorization": True},
    )
    app.state.settings = settings

    @contextlib.asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        """Create and dispose of process-wide resources exactly once."""
        logger.info(
            "app_starting",
            version=API_VERSION,
            config=settings.safe_summary(),
        )
        engine = create_engine(settings)
        redis_client = create_redis(settings)
        application.state.engine = engine
        application.state.redis = redis_client
        try:
            yield
        finally:
            logger.info("app_stopping")
            await redis_client.aclose()
            await engine.dispose()

    app.router.lifespan_context = lifespan

    # Middleware: outermost first. CORS must wrap the request-id middleware so
    # browser preflights also receive the correlation header.
    app.add_middleware(RequestContextMiddleware, header_name=settings.request_id_header)
    if settings.allowed_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.allowed_origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
            expose_headers=[settings.request_id_header],
            max_age=600,
        )

    register_exception_handlers(app)
    app.include_router(health_router)

    return app


def run() -> None:  # pragma: no cover - console-script convenience wrapper
    """``mokama-api`` entry point."""
    import uvicorn

    settings = get_settings()
    uvicorn.run(
        "app.main:create_app",
        factory=True,
        host="0.0.0.0",  # noqa: S104 - container/preview binding
        port=8000,
        log_config=None,
        log_level=settings.log_level.lower(),
    )


__all__ = ["create_app", "run"]
