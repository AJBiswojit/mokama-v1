"""Dependency providers shared by routers.

Prompt 00 kept this intentionally small (settings, and the lifecycle-owned
resources on ``app.state``). Prompt 01 adds the providers the rest of the build
depends on: the injectable clock, the Redis client and limiter, the idempotency
store, and the Unit of Work.

Two rules hold this together:

* **Nothing here opens a connection at import or at app-construction time.** The
  lifespan owns connection creation, so ``create_app()`` stays free of I/O and a
  test can build an app without services.
* **Everything is overridable.** Every provider reads from ``app.state`` or a
  factory, so ``app.dependency_overrides`` and a test-injected settings object are
  enough to test any route in isolation - including the FrozenClock.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Any

from fastapi import Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.clock import Clock
from app.core.config import Settings
from app.core.idempotency import IdempotencyStore
from app.core.ratelimit import RateLimiter
from app.core.uow import UnitOfWork


def get_settings_dep(request: Request) -> Settings:
    """Return the settings object created by ``create_app``.

    Reading from ``app.state`` keeps a single source of truth per process and
    lets tests inject a different settings object without touching globals.
    """
    settings: Settings = request.app.state.settings
    return settings


def get_clock(request: Request) -> Clock:
    """The injected clock (SystemClock in production, FrozenClock in tests)."""
    clock: Clock = request.app.state.clock
    return clock


def get_sessionmaker(request: Request) -> async_sessionmaker[AsyncSession]:
    """The process-wide session factory created by the lifespan."""
    sessionmaker: async_sessionmaker[AsyncSession] = request.app.state.sessionmaker
    return sessionmaker


def get_idempotency_store(request: Request) -> IdempotencyStore:
    """The idempotency store bound to this process's settings and clock."""
    store: IdempotencyStore = request.app.state.idempotency_store
    return store


def get_rate_limiter(request: Request) -> RateLimiter:
    """The process-wide rate limiter (lazily wrapped around the Redis client)."""
    limiter: RateLimiter = request.app.state.rate_limiter
    return limiter


async def get_unit_of_work(request: Request) -> AsyncIterator[UnitOfWork]:
    """One Unit of Work per request, committed on success and closed always.

    ``with_unit_of_work`` already implements the transaction contract; this
    wrapper exists so FastAPI resolves the session factory from ``app.state``
    rather than from a module-level global, which keeps tests able to point a
    single app at a different database.
    """
    sessionmaker = get_sessionmaker(request)
    async with UnitOfWork(sessionmaker) as uow:
        await uow.apply_timeouts()
        yield uow


SettingsDep = Annotated[Settings, Depends(get_settings_dep)]
ClockDep = Annotated[Clock, Depends(get_clock)]
UnitOfWorkDep = Annotated[UnitOfWork, Depends(get_unit_of_work)]
SessionmakerDep = Annotated[async_sessionmaker[AsyncSession], Depends(get_sessionmaker)]
IdempotencyStoreDep = Annotated[IdempotencyStore, Depends(get_idempotency_store)]
RateLimiterDep = Annotated[RateLimiter, Depends(get_rate_limiter)]


def state_or_none(request: Request, name: str) -> Any:
    """Read an optional ``app.state`` attribute (used by health and tests)."""
    return getattr(request.app.state, name, None)


__all__ = [
    "ClockDep",
    "IdempotencyStoreDep",
    "RateLimiterDep",
    "SessionmakerDep",
    "SettingsDep",
    "UnitOfWorkDep",
    "get_clock",
    "get_idempotency_store",
    "get_rate_limiter",
    "get_sessionmaker",
    "get_settings_dep",
    "get_unit_of_work",
    "state_or_none",
]
