"""ASGI application factory for the MoKama API.

Prompt 00 scope: process skeleton, configuration safeguards, lifecycle-managed
engine/Redis, request correlation, the error envelope, and the two health
signals and, from Prompt 03, the public reference endpoints under ``/api/v1``.

Run locally::

    uvicorn app.main:create_app --factory --reload
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from typing import Final

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.base import RequestResponseEndpoint

from app.api.health import API_VERSION
from app.api.health import router as health_router
from app.api.reference import router as reference_router
from app.core.async_diagnostics import emit_async_diagnostic
from app.core.clock import Clock, SystemClock
from app.core.config import Settings, get_settings
from app.core.db import create_engine, create_sessionmaker
from app.core.errors import register_exception_handlers
from app.core.idempotency import IdempotencyStore
from app.core.logging import configure_logging, get_logger
from app.core.ratelimit import RateLimiter
from app.core.redis import SlidingWindowLimiter, create_redis
from app.core.request_context import RequestContextMiddleware
from app.modules.admin_auth.credentials import HashSlots
from app.modules.admin_auth.router import router as admin_auth_router
from app.modules.admin_console.ops_router import router as admin_ops_router
from app.modules.admin_console.router import router as admin_console_router
from app.modules.ai.consent_router import router as ai_consent_router
from app.modules.ai.feature_router import router as ai_feature_router
from app.modules.ai.router import router as ai_router
from app.modules.ai.sarvam.provider import (
    build_llm_provider,
    build_stt_provider,
    build_tts_provider,
)
from app.modules.auth.router import router as auth_router
from app.modules.discovery.router import router as discovery_router
from app.modules.disputes.router import router as disputes_router
from app.modules.honour.router import router as honour_router
from app.modules.jobs.router import router as jobs_router
from app.modules.notifications.router import router as notifications_router
from app.modules.payments.router import dev_router as mock_payments_router
from app.modules.payments.router import router as payments_router
from app.modules.reference.settings_service import (
    SETTINGS_LISTENER_CLEANUP_TIMEOUT_SECONDS,
    SettingsService,
)
from app.modules.requests.router import router as requests_router
from app.modules.safety.router import router as safety_router
from app.modules.users.file_router import router as files_router
from app.modules.users.recovery_router import router as recovery_router
from app.modules.users.router import router as users_router
from app.modules.work.attendance_router import router as attendance_router
from app.modules.work.router import router as work_router

APP_NAME: Final[str] = "MoKama API"


async def _stop_settings_listener(
    settings_service: SettingsService,
    listener: asyncio.Task[None],
    *,
    timeout_seconds: float,
) -> tuple[bool, BaseException | None]:
    """Signal, cancel, and await listener termination before shared resources close.

    Returns whether the shutdown budget was exceeded and any listener failure.
    Even on budget overrun, it does not abandon the task: it sends a final
    cancellation and awaits actual termination before the caller closes Redis.
    """
    settings_service.stop_invalidation_listener()
    listener.cancel()
    stopped, _ = await asyncio.wait({listener}, timeout=timeout_seconds)
    exceeded = not stopped
    if exceeded:
        listener.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await listener
    if listener.cancelled():
        return exceeded, None
    return exceeded, listener.exception()


def create_app(settings: Settings | None = None, *, clock: Clock | None = None) -> FastAPI:
    """Build the FastAPI application.

    ``settings`` may be injected by tests. When omitted the environment is read
    through the cached accessor, which raises
    :class:`app.core.config.ConfigurationError` for unsafe production settings -
    the process then fails to start, as Part C5 requires.

    ``clock`` is injected the same way (Prompt 01 item 4). Production uses
    :class:`~app.core.clock.SystemClock`; tests pass a
    :class:`~app.core.clock.FrozenClock` so business deadlines are deterministic
    without patching ``datetime`` globally.
    """
    settings = settings or get_settings()
    clock = clock or SystemClock()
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
    app.state.clock = clock
    app.state.admin_hash_slots = HashSlots()

    @app.middleware("http")
    async def admin_no_store(request: Request, call_next: RequestResponseEndpoint) -> Response:
        response = await call_next(request)
        if request.url.path.startswith("/api/v1/admin/"):
            response.headers["Cache-Control"] = "no-store"
        return response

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
        application.state.sessionmaker = create_sessionmaker(engine)
        # Production AI provider. An injected provider (tests, or a deliberate override) is kept.
        # When nothing is configured the route fails closed; no fake is substituted silently.
        if not hasattr(application.state, "llm_provider"):
            application.state.llm_provider = build_llm_provider(settings)
        llm_provider = application.state.llm_provider
        if not hasattr(application.state, "stt_provider"):
            application.state.stt_provider = build_stt_provider(settings)
        stt_provider = application.state.stt_provider
        if not hasattr(application.state, "tts_provider"):
            application.state.tts_provider = build_tts_provider(settings)
        tts_provider = application.state.tts_provider
        # Built eagerly so a request never pays construction cost, and so the
        # scripts are registered once per process.
        application.state.rate_limiter = RateLimiter(SlidingWindowLimiter(redis_client), settings)
        application.state.idempotency_store = IdempotencyStore(settings, clock)
        settings_service = SettingsService(application.state.sessionmaker)
        application.state.settings_service = settings_service
        # Drops the settings snapshot whenever another process commits a change (D7).
        emit_async_diagnostic("lifespan", "before_listener_task_create")
        invalidation_listener = asyncio.create_task(
            settings_service.run_invalidation_listener(redis_client),
            name="settings-invalidation-listener",
        )
        emit_async_diagnostic("lifespan", "listener_task_created")
        try:
            yield
        finally:
            logger.info("app_stopping")
            emit_async_diagnostic("lifespan", "before_listener_cancel")
            listener_shutdown_budget = (
                settings.redis_socket_timeout_seconds
                + settings.redis_connect_timeout_seconds
                + SETTINGS_LISTENER_CLEANUP_TIMEOUT_SECONDS
            )
            shutdown_over_budget, listener_error = await _stop_settings_listener(
                settings_service,
                invalidation_listener,
                timeout_seconds=listener_shutdown_budget,
            )
            if shutdown_over_budget:
                emit_async_diagnostic("lifespan", "listener_shutdown_budget_exceeded")
            emit_async_diagnostic("lifespan", "listener_task_stopped")
            try:
                emit_async_diagnostic("lifespan", "before_redis_close")
                await redis_client.aclose()
                emit_async_diagnostic("lifespan", "redis_closed")
                if llm_provider is not None and hasattr(llm_provider, "aclose"):
                    await llm_provider.aclose()
                if stt_provider is not None and hasattr(stt_provider, "aclose"):
                    await stt_provider.aclose()
                if tts_provider is not None and hasattr(tts_provider, "aclose"):
                    await tts_provider.aclose()
            finally:
                emit_async_diagnostic("lifespan", "before_engine_dispose")
                await engine.dispose()
                emit_async_diagnostic("lifespan", "engine_disposed")
            if shutdown_over_budget:
                raise TimeoutError(
                    "settings invalidation listener exceeded its shutdown budget"
                ) from listener_error
            if listener_error is not None:
                raise listener_error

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
    app.include_router(reference_router, prefix="/api/v1")
    app.include_router(admin_auth_router, prefix="/api/v1")
    app.include_router(admin_console_router, prefix="/api/v1")
    app.include_router(admin_ops_router, prefix="/api/v1")
    app.include_router(auth_router, prefix="/api/v1")
    app.include_router(honour_router, prefix="/api/v1")
    # Discovery precedes jobs so GET /jobs/feed is not shadowed by /jobs/{id}.
    app.include_router(discovery_router, prefix="/api/v1")
    app.include_router(jobs_router, prefix="/api/v1")
    app.include_router(requests_router, prefix="/api/v1")
    app.include_router(users_router, prefix="/api/v1")
    app.include_router(files_router, prefix="/api/v1")
    app.include_router(recovery_router, prefix="/api/v1")
    app.include_router(notifications_router, prefix="/api/v1")
    app.include_router(payments_router, prefix="/api/v1")
    app.include_router(work_router, prefix="/api/v1")
    app.include_router(attendance_router, prefix="/api/v1")
    app.include_router(ai_router, prefix="/api/v1")
    app.include_router(ai_feature_router, prefix="/api/v1")
    app.include_router(ai_consent_router, prefix="/api/v1")
    app.include_router(disputes_router, prefix="/api/v1")
    app.include_router(safety_router, prefix="/api/v1")
    if not settings.is_production:
        app.include_router(mock_payments_router)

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
        access_log=False,
    )


__all__ = ["create_app", "run"]
